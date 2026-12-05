"""Long-lived session hardening tests (SSE resumability, Streamable
HTTP session recovery, DELETE termination, request timeouts).

All servers are in-process stdlib http.server instances, following the
pattern of tests/test_http.py.
"""

import importlib.util
import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mcp_testbench.client import HTTPClient, MCPError, SSEClient

ROOT = Path(__file__).resolve().parent.parent


def _load_echo_handle():
    spec = importlib.util.spec_from_file_location(
        "echo_server_mod_hardening", str(ROOT / "examples" / "echo_server.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.handle


ECHO_HANDLE = _load_echo_handle()


@pytest.fixture()
def make_server():
    servers = []

    def _make(handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield _make
    for server in servers:
        server.shutdown()
        server.server_close()


# -- (a) SSE resumability -----------------------------------------------------


class _ResumableSSEHandler(BaseHTTPRequestHandler):
    """Drops the stream right after the first (initialize) response,
    then expects Last-Event-ID on reconnect and replays that event."""

    outbox = queue.Queue()
    stop = threading.Event()
    lock = threading.Lock()
    next_id = 0
    last_sent = None
    get_last_event_ids = []
    replayed = 0
    dropped = False

    def log_message(self, *args):
        pass

    @classmethod
    def reset(cls):
        cls.outbox = queue.Queue()
        cls.stop = threading.Event()
        cls.next_id = 0
        cls.last_sent = None
        cls.get_last_event_ids = []
        cls.replayed = 0
        cls.dropped = False

    def _send_event(self, eid, payload):
        body = (
            f"id: {eid}\nevent: message\ndata: {json.dumps(payload)}\n\n"
        ).encode()
        self.wfile.write(body)
        self.wfile.flush()
        type(self).last_sent = (eid, payload)

    def do_GET(self):
        cls = type(self)
        # HTTPMessage.get is case-insensitive (urllib re-cases the wire
        # header), unlike a plain dict lookup.
        cls.get_last_event_ids.append(self.headers.get("Last-Event-ID"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            self.wfile.write(b"event: endpoint\ndata: /messages?session=r\n\n")
            self.wfile.flush()
            last_event_id = self.headers.get("Last-Event-ID")
            if last_event_id is not None and cls.last_sent is not None:
                eid, payload = cls.last_sent
                self._send_event(eid, payload)  # the replayed duplicate
                cls.replayed += 1
            while not cls.stop.is_set():
                try:
                    eid, payload = cls.outbox.get(timeout=0.2)
                except queue.Empty:
                    continue
                self._send_event(eid, payload)
                if eid == 1 and not cls.dropped:
                    cls.dropped = True
                    return  # drop the stream mid-session
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        cls = type(self)
        length = int(self.headers.get("Content-Length") or 0)
        msg = json.loads(self.rfile.read(length) or b"{}")
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()
        if "id" in msg:
            with cls.lock:
                cls.next_id += 1
                eid = cls.next_id
            result = ECHO_HANDLE(msg)
            payload = {"jsonrpc": "2.0", "id": msg["id"], "result": result or {}}
            cls.outbox.put((eid, payload))


def test_sse_resumes_with_last_event_id_and_deduplicates(make_server):
    _ResumableSSEHandler.reset()
    base = make_server(_ResumableSSEHandler)
    try:
        with SSEClient(base + "/sse", timeout=10) as client:
            tools = client.list_tools()
            result = client.call_tool("add", {"a": 1, "b": 2})
            # give the reader a beat to settle, then check dedup state
            deadline = time.time() + 5
            while time.time() < deadline and client._last_event_id != "3":
                time.sleep(0.05)
        assert sorted(t["name"] for t in tools) == ["add", "echo"]
        assert result["content"][0]["text"] == "3"
        # exactly one reconnect, and it resumed from the initialize event
        assert _ResumableSSEHandler.get_last_event_ids == [None, "1"]
        assert _ResumableSSEHandler.replayed == 1
        # the replayed duplicate of event 1 was NOT processed again:
        # nothing stale is left pending, and each id was seen once
        assert client._pending == {}
        assert client._last_event_id == "3"
        assert list(client._seen_event_ids) == ["1", "2", "3"]
    finally:
        _ResumableSSEHandler.stop.set()


# -- (b/c) Streamable HTTP session lifecycle ----------------------------------


class _SessionHandler(BaseHTTPRequestHandler):
    """Streamable HTTP fake with server-side session memory loss.

    mode "forget_once":   the first tools/list with a valid session gets
                          a 404 and the session is forgotten.
    mode "forget_always": every tools/list gets a 404 + forget.
    mode "normal":        sessions behave.
    """

    mode = "normal"
    issue_session = True
    initialize_count = 0
    tools_list_attempts = 0
    deletes = []
    _counter = 0
    _valid_session = None

    def log_message(self, *args):
        pass

    @classmethod
    def reset(cls, mode="normal", issue_session=True):
        cls.mode = mode
        cls.issue_session = issue_session
        cls.initialize_count = 0
        cls.tools_list_attempts = 0
        cls.deletes = []
        cls._counter = 0
        cls._valid_session = None

    def _respond(self, msg, session=None):
        payload = {"jsonrpc": "2.0", "id": msg["id"], "result": ECHO_HANDLE(msg) or {}}
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if session:
            self.send_header("Mcp-Session-Id", session)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, text):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        cls = type(self)
        length = int(self.headers.get("Content-Length") or 0)
        msg = json.loads(self.rfile.read(length) or b"{}")
        if "id" not in msg:  # notification
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if msg.get("method") == "initialize":
            cls.initialize_count += 1
            cls._counter += 1
            session = f"sess-{cls._counter}" if cls.issue_session else None
            cls._valid_session = session
            self._respond(msg, session=session)
            return
        if msg.get("method") == "tools/list":
            cls.tools_list_attempts += 1
        if cls.issue_session:
            if self.headers.get("Mcp-Session-Id") != cls._valid_session:
                self._error(404, "unknown session")
                return
            if msg.get("method") == "tools/list" and cls.mode in (
                "forget_once",
                "forget_always",
            ):
                if cls.mode == "forget_once":
                    cls.mode = "normal"
                cls._valid_session = None  # server forgot the session
                self._error(404, "session expired")
                return
        self._respond(msg)

    def do_DELETE(self):
        type(self).deletes.append(self.headers.get("Mcp-Session-Id"))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


def test_http_stale_session_reinitializes_once_and_retries(make_server):
    _SessionHandler.reset(mode="forget_once")
    url = make_server(_SessionHandler) + "/mcp"
    with HTTPClient(url, timeout=10) as client:
        tools = client.list_tools()
    assert sorted(t["name"] for t in tools) == ["add", "echo"]
    assert _SessionHandler.initialize_count == 2  # initial + one re-init
    assert _SessionHandler.tools_list_attempts == 2  # 404 + one retry
    assert client.session_id is None  # cleared by close()'s DELETE
    assert _SessionHandler.deletes == ["sess-2"]


def test_http_second_404_surfaces_an_error(make_server):
    _SessionHandler.reset(mode="forget_always")
    url = make_server(_SessionHandler) + "/mcp"
    client = HTTPClient(url, timeout=10)
    client.start()
    with pytest.raises(MCPError, match="404"):
        client.list_tools()
    client.close()
    # exactly one re-initialize was attempted, not a retry loop
    assert _SessionHandler.initialize_count == 2
    assert _SessionHandler.tools_list_attempts == 2


def test_http_close_sends_delete_with_session_id(make_server):
    _SessionHandler.reset(mode="normal")
    url = make_server(_SessionHandler) + "/mcp"
    with HTTPClient(url, timeout=10) as client:
        assert client.session_id == "sess-1"
        client.list_tools()
    assert _SessionHandler.deletes == ["sess-1"]


def test_http_close_without_session_sends_no_delete(make_server):
    _SessionHandler.reset(mode="normal", issue_session=False)
    url = make_server(_SessionHandler) + "/mcp"
    with HTTPClient(url, timeout=10) as client:
        assert client.session_id is None
        client.list_tools()
    assert _SessionHandler.deletes == []


# -- (d) timeout ---------------------------------------------------------------


class _HungHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        time.sleep(30)  # never answers within any sane test timeout


def test_http_timeout_fires_on_hung_server(make_server):
    url = make_server(_HungHandler) + "/mcp"
    client = HTTPClient(url, timeout=1)
    started = time.time()
    with pytest.raises(MCPError):
        client.start()
    assert time.time() - started < 10
