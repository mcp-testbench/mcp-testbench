"""End-to-end tests for the HTTP transports (v0.2).

- Streamable HTTP against examples/echo_server_http.py (subprocess):
  plain JSON endpoint, SSE-framed endpoint, session-id capture, CLI.
- Custom headers against an in-process recording server.
- Legacy SSE transport against an in-process legacy SSE server.
"""

import importlib.util
import json
import queue
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mcp_testbench.cli import main
from mcp_testbench.client import HTTPClient, SSEClient
from mcp_testbench.schema import fetch_schema

ROOT = Path(__file__).resolve().parent.parent
HTTP_SERVER = str(ROOT / "examples" / "echo_server_http.py")


def _load_echo_handle():
    spec = importlib.util.spec_from_file_location(
        "echo_server_mod", str(ROOT / "examples" / "echo_server.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.handle


ECHO_HANDLE = _load_echo_handle()


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_port(port, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"server on port {port} did not start")


@pytest.fixture(scope="module")
def http_url():
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, HTTP_SERVER, str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_port(port)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_http_client_lists_and_calls(http_url):
    with HTTPClient(http_url) as client:
        schema = fetch_schema(client)
        assert client.session_id  # Mcp-Session-Id captured from initialize
        result = client.call_tool("add", {"a": 2, "b": 3})
    assert [t["name"] for t in schema["tools"]] == ["add", "echo"]
    assert schema["serverInfo"]["name"] == "mcp-testbench-echo"
    assert result["structuredContent"] == {"result": 5}


def test_http_client_sse_framed_responses(http_url):
    sse_url = http_url + "-sse"
    with HTTPClient(sse_url) as client:
        tools = client.list_tools()
        result = client.call_tool("echo", {"text": "via sse frame"})
    assert sorted(t["name"] for t in tools) == ["add", "echo"]
    assert result["content"][0]["text"] == "via sse frame"


def test_http_cli_inspect_snapshot_check_replay(http_url, tmp_path):
    assert main(["inspect", "--url", http_url]) == 0
    snap = str(tmp_path / "http-snap.json")
    assert main(["snapshot", "-o", snap, "--url", http_url]) == 0
    assert main(["check", snap, "--url", http_url]) == 0
    calls = tmp_path / "calls.jsonl"
    calls.write_text(
        '{"tool": "add", "arguments": {"a": 2, "b": 3}, '
        '"expect": {"structured": {"result": 5}, "json_path": {"result": 5}}}\n',
        encoding="utf-8",
    )
    assert main(["replay", str(calls), "--url", http_url]) == 0


def test_http_lint_clean(http_url, capsys):
    assert main(["lint", "--url", http_url]) == 0
    assert "0 error(s), 0 warning(s)" in capsys.readouterr().out


@pytest.fixture
def mcp_url(http_url):
    return http_url


def test_pytest_plugin_with_url_fixture(mcp_schema, mcp_client):
    assert [t["name"] for t in mcp_schema["tools"]] == ["add", "echo"]
    assert mcp_client.call_tool("echo", {"text": "hi"})["content"][0]["text"] == "hi"


# -- custom headers ----------------------------------------------------------


class _RecordingHandler(BaseHTTPRequestHandler):
    seen_headers = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        type(self).seen_headers.append(dict(self.headers.items()))
        length = int(self.headers.get("Content-Length") or 0)
        msg = json.loads(self.rfile.read(length) or b"{}")
        if "id" not in msg:
            body = b""
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        payload = {"jsonrpc": "2.0", "id": msg["id"], "result": ECHO_HANDLE(msg) or {}}
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def recording_url():
    _RecordingHandler.seen_headers = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/mcp"
    finally:
        server.shutdown()
        server.server_close()


def test_http_custom_headers_are_sent(recording_url):
    with HTTPClient(recording_url, headers={"Authorization": "Bearer test-token"}) as client:
        client.list_tools()
    assert _RecordingHandler.seen_headers
    assert all(
        h.get("Authorization") == "Bearer test-token" for h in _RecordingHandler.seen_headers
    )


def test_http_custom_headers_list_form(recording_url):
    with HTTPClient(recording_url, headers=["X-Api-Key: abc123"]) as client:
        client.list_tools()
    assert all(
        h.get("X-Api-Key") == "abc123" for h in _RecordingHandler.seen_headers
    )


# -- legacy SSE transport ----------------------------------------------------


class _LegacySSEHandler(BaseHTTPRequestHandler):
    outbox = queue.Queue()
    stop = threading.Event()

    def log_message(self, *args):
        pass

    def do_GET(self):
        if not self.path.startswith("/sse"):
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            self.wfile.write(b"event: endpoint\ndata: /messages?session=test\n\n")
            self.wfile.flush()
            while not type(self).stop.is_set():
                try:
                    payload = type(self).outbox.get(timeout=0.2)
                except queue.Empty:
                    continue
                body = f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
                self.wfile.write(body)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        msg = json.loads(self.rfile.read(length) or b"{}")
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()
        if "id" in msg:
            result = ECHO_HANDLE(msg)
            payload = {"jsonrpc": "2.0", "id": msg["id"], "result": result or {}}
            type(self).outbox.put(payload)


@pytest.fixture()
def legacy_sse_url():
    _LegacySSEHandler.outbox = queue.Queue()
    _LegacySSEHandler.stop = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LegacySSEHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/sse"
    finally:
        _LegacySSEHandler.stop.set()
        server.shutdown()
        server.server_close()


def test_legacy_sse_client(legacy_sse_url):
    with SSEClient(legacy_sse_url, timeout=10) as client:
        tools = client.list_tools()
        result = client.call_tool("add", {"a": 4, "b": 1})
    assert sorted(t["name"] for t in tools) == ["add", "echo"]
    assert result["content"][0]["text"] == "5"
