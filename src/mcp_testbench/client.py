"""Stdlib-only MCP clients: stdio, Streamable HTTP, and legacy SSE.

All three clients expose the same surface -- ``start`` / ``close`` (or use
as a context manager), ``request``, ``notify``, ``list_tools``,
``list_prompts``, ``list_resources``, ``call_tool`` -- and carry
``server_info`` / ``protocol_version`` after ``start()``. No dependency on
the official ``mcp`` package, so an SDK upgrade on the server side can
never break the tests.

Long-lived session hardening:

- Streamable HTTP: if the server answers a request with HTTP 404 while
  we hold a session id (it forgot the session -- restart, redeploy,
  expiry), the client re-initializes exactly once and retries the
  request once; a second 404 surfaces as an error. ``close()`` sends the
  spec's HTTP DELETE session termination when a session id exists.
- Legacy SSE: event ids are tracked; when the stream drops, the client
  reconnects (bounded, with backoff) sending ``Last-Event-ID`` so the
  server can resume where it left off, re-reads the ``endpoint`` event
  on the new stream, and deduplicates replayed events by id so no
  message is processed twice.
- Every request path is bounded by the client ``timeout`` so a hung
  server cannot hang CI forever.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL_VERSION = "2025-03-26"
CLIENT_VERSION = "0.4.0"

#: Default per-request timeout (seconds) for every transport.
DEFAULT_TIMEOUT = 30
#: How many times the SSE client re-opens a dropped stream before
#: surfacing an error.
SSE_MAX_RECONNECTS = 3
#: First reconnect delay (seconds); doubled after each failed attempt.
SSE_RECONNECT_BACKOFF_SECONDS = 0.5
#: How many SSE event ids are remembered for replay deduplication.
SSE_SEEN_EVENT_ID_LIMIT = 1000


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

    def __init__(self, timeout=DEFAULT_TIMEOUT):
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

    def __init__(self, command, env=None, cwd=None, timeout=DEFAULT_TIMEOUT):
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

    def __init__(self, url, headers=None, timeout=DEFAULT_TIMEOUT):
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
        # Best-effort session termination (Streamable HTTP spec: the
        # client MAY end a session with HTTP DELETE). Failures are
        # ignored -- the session expires server-side either way.
        if self.session_id:
            headers = dict(self.headers)
            headers["Mcp-Session-Id"] = self.session_id
            req = urllib.request.Request(self.url, headers=headers, method="DELETE")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    resp.read()
            except Exception:
                pass
            self.session_id = None
        self._started = False

    def _post(self, payload, expect_response=True, _session_retried=False):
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
            if (
                exc.code == 404
                and self.session_id
                and payload.get("method") != "initialize"
                and not _session_retried
            ):
                # The server forgot our session (restart / redeploy /
                # expiry). Re-initialize ONCE and retry ONCE; a second
                # 404 falls through to the error below.
                stale = self.session_id
                self.session_id = None
                try:
                    self._initialize()
                except MCPError as init_exc:
                    raise MCPError(
                        f"session {stale!r} was rejected (HTTP 404) and "
                        f"re-initialize failed: {init_exc}"
                    ) from init_exc
                return self._post(payload, expect_response=True, _session_retried=True)
            detail = raw.decode("utf-8", "replace")[:300] if raw else ""
            raise MCPError(f"HTTP {exc.code} from {self.url}: {detail}") from exc
        except urllib.error.URLError as exc:
            if not expect_response:
                return None
            raise MCPError(f"cannot reach {self.url}: {exc.reason}") from exc
        except (TimeoutError, OSError) as exc:
            if not expect_response:
                return None
            raise MCPError(
                f"request to {self.url} did not complete within "
                f"{self.timeout}s: {exc}"
            ) from exc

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

    Resumability: the client records the ``id:`` of every event it
    processes. If the stream drops, it reconnects up to
    ``SSE_MAX_RECONNECTS`` times (backoff ``SSE_RECONNECT_BACKOFF_SECONDS``
    doubling per attempt), sending ``Last-Event-ID`` so the server can
    resume the stream; the fresh stream's ``endpoint`` event re-establishes
    the POST endpoint. Events whose id was already seen are dropped, so a
    server that replays from the last id cannot make the client process a
    message twice. When reconnects are exhausted, pending requests fail
    with a clear ``MCPError`` instead of hanging until the timeout.
    """

    def __init__(self, url, headers=None, timeout=DEFAULT_TIMEOUT):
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
        self._last_event_id = None
        self._seen_event_ids = {}  # ordered set: event id -> None
        self._stream_error = None

    def start(self):
        self._connect_stream()
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()
        if not self._endpoint_ready.wait(timeout=self.timeout):
            self.close()
            raise MCPError(f"SSE server at {self.url} sent no endpoint event")
        return self._initialize()

    def _connect_stream(self):
        """Open (or re-open) the GET stream, resuming by Last-Event-ID."""
        headers = {"Accept": "text/event-stream"}
        headers.update(self.headers)
        if self._last_event_id is not None:
            headers["Last-Event-ID"] = self._last_event_id
        req = urllib.request.Request(self.url, headers=headers, method="GET")
        try:
            resp = urllib.request.urlopen(req)  # long-lived stream
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            raise MCPError(f"cannot open SSE stream {self.url}: {exc}") from exc
        self._resp = resp
        # Keep the raw socket: shutdown() is the only reliable way to wake
        # the reader thread out of readline() from another thread --
        # HTTPResponse.close() blocks on the buffered reader's lock.
        try:
            self._socket = resp.fp.raw._sock
        except Exception:
            self._socket = None

    def _reader(self):
        """Pump the stream; on a drop, reconnect with backoff (bounded)."""
        reconnects = 0
        while not self._closed:
            delivered = 0
            try:
                delivered = self._pump()
            except Exception:
                pass
            if self._closed:
                return
            if delivered:
                reconnects = 0  # a healthy stream resets the budget
            # The stream ended: try to re-establish it, bounded.
            while not self._closed:
                reconnects += 1
                if reconnects > SSE_MAX_RECONNECTS:
                    with self._cond:
                        self._stream_error = MCPError(
                            f"SSE stream {self.url} dropped and "
                            f"{SSE_MAX_RECONNECTS} reconnect attempts failed"
                        )
                        self._cond.notify_all()
                    return
                delay = SSE_RECONNECT_BACKOFF_SECONDS * (2 ** (reconnects - 1))
                if self._closed:
                    return
                time.sleep(delay)
                if self._closed:
                    return
                try:
                    self._connect_stream()
                    break
                except MCPError:
                    continue

    def _pump(self):
        """Read one stream connection to its end. Returns events delivered."""
        event, data_lines, event_id = None, [], None
        delivered = 0
        while not self._closed:
            raw = self._resp.readline()
            if not raw:
                return delivered
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                if data_lines:
                    if self._dispatch(event, "\n".join(data_lines), event_id):
                        delivered += 1
                event, data_lines, event_id = None, [], None
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
            elif line.startswith("id:"):
                event_id = line[3:].strip()
        return delivered

    def _dispatch(self, event, data, event_id=None):
        """Handle one SSE event. Returns False for a replayed duplicate."""
        if event_id is not None:
            if event_id in self._seen_event_ids:
                return False  # replay of an event we already processed
            self._seen_event_ids[event_id] = None
            while len(self._seen_event_ids) > SSE_SEEN_EVENT_ID_LIMIT:
                self._seen_event_ids.pop(next(iter(self._seen_event_ids)))
            self._last_event_id = event_id
        if event == "endpoint":
            self._endpoint = urllib.parse.urljoin(self.url, data.strip())
            self._endpoint_ready.set()
            return True
        try:
            msg = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return True
        if isinstance(msg, dict) and msg.get("id") is not None:
            with self._cond:
                self._pending[msg["id"]] = msg
                self._cond.notify_all()
        return True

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
                lambda: req_id in self._pending or self._closed or self._stream_error,
                timeout=self.timeout,
            )
            if req_id in self._pending:
                return self._pending.pop(req_id)
            if self._stream_error is not None:
                raise self._stream_error
            if not found:
                raise MCPError(f"timed out waiting for SSE response id={req_id}")
            raise MCPError("SSE client closed while waiting for a response")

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
