"""pytest plugin: fixtures and helpers for MCP server contract tests.

Configure the server under test in any of these ways:

- ``mcp_server_command`` fixture -> a stdio command list / string;
- ``mcp_url`` fixture -> a Streamable HTTP server URL;
- ``mcp_definition_file`` fixture -> a path to an offline JSON definition;
- the ``--mcp-server`` / ``--mcp-url`` / ``--mcp-definition`` command-line
  options (plus ``--mcp-header "Name: value"`` for HTTP auth headers);
- the ``mcp_server`` / ``mcp_url`` / ``mcp_definition`` ini keys.

Fixtures:

- ``mcp_client``  -- a started client (stdio or HTTP, per configuration)
- ``mcp_schema``  -- the server's normalized schema snapshot (live or offline)
- ``mcp_snapshot`` -- callable asserting a schema matches a committed snapshot
- ``mcp_lint``    -- callable returning lint findings for a schema
  (defaults to the configured server's schema)
"""

from __future__ import annotations

import shlex

import pytest

from .client import HTTPClient, MCPClient, parse_headers
from .diff import diff_snapshots, has_breaking
from .lint import has_lint_errors, lint_schema
from .schema import fetch_schema, load_definition, load_snapshot, save_snapshot


def pytest_addoption(parser):
    group = parser.getgroup("mcp-testbench")
    group.addoption("--mcp-server", action="store", default=None,
                    help="command that starts the MCP server under test (stdio)")
    group.addoption("--mcp-url", action="store", default=None,
                    help="URL of the MCP server under test (Streamable HTTP)")
    group.addoption("--mcp-header", action="append", default=[],
                    help='extra HTTP header for --mcp-url, e.g. "Authorization: Bearer X"')
    group.addoption("--mcp-definition", action="store", default=None,
                    help="offline JSON server definition file to test instead of a live server")
    group.addoption("--mcp-update-snapshots", action="store_true", default=False,
                    help="rewrite mcp-testbench snapshots instead of comparing against them")
    parser.addini("mcp_server", "command that starts the MCP server under test", default="")
    parser.addini("mcp_url", "URL of the MCP server under test (Streamable HTTP)", default="")
    parser.addini("mcp_definition", "offline JSON server definition file", default="")


def _server_command(request):
    cmd = request.config.getoption("--mcp-server") or request.config.getini("mcp_server")
    return shlex.split(cmd) if isinstance(cmd, str) and cmd else cmd


def _server_url(request):
    return request.config.getoption("--mcp-url") or request.config.getini("mcp_url")


def _headers(request):
    return parse_headers(request.config.getoption("--mcp-header") or [])


def _definition_path(request):
    return request.config.getoption("--mcp-definition") or request.config.getini("mcp_definition")


def _make_client(request, command=None, url=None):
    if url:
        return HTTPClient(url, headers=_headers(request))
    if isinstance(command, str):
        command = shlex.split(command)
    if command:
        return MCPClient(command)
    return None


@pytest.fixture
def mcp_server_command():
    """Override in your conftest to return the server command (list or str)."""
    return None


@pytest.fixture
def mcp_url():
    """Override in your conftest to return the server's Streamable HTTP URL."""
    return None


@pytest.fixture
def mcp_definition_file():
    """Override in your conftest to return an offline definition file path."""
    return None


@pytest.fixture
def mcp_client(request, mcp_server_command, mcp_url):
    url = mcp_url or _server_url(request)
    command = None if url else (mcp_server_command or _server_command(request))
    client = _make_client(request, command=command, url=url)
    if client is None:
        pytest.skip("no MCP server configured (--mcp-server / --mcp-url / fixtures)")
    with client:
        yield client


@pytest.fixture
def mcp_schema(request, mcp_definition_file, mcp_server_command, mcp_url):
    definition = mcp_definition_file or _definition_path(request)
    if definition:
        return load_definition(definition)
    url = mcp_url or _server_url(request)
    command = None if url else (mcp_server_command or _server_command(request))
    client = _make_client(request, command=command, url=url)
    if client is None:
        pytest.skip("no MCP server or definition configured")
    with client:
        return fetch_schema(client)


@pytest.fixture
def mcp_snapshot(request):
    def _assert(schema, path):
        import os

        if request.config.getoption("--mcp-update-snapshots") or not os.path.exists(path):
            save_snapshot(schema, path)
            return []
        changes = diff_snapshots(load_snapshot(path), schema)
        breaking = [c for c in changes if c.severity == "breaking"]
        assert not breaking, "breaking MCP schema changes:\n" + "\n".join(
            str(c) for c in changes
        )
        return changes

    return _assert


@pytest.fixture
def mcp_lint(request):
    def _lint(schema=None, strict=False):
        if schema is None:
            schema = request.getfixturevalue("mcp_schema")
        findings = lint_schema(schema)
        if strict:
            assert not findings, "MCP lint findings:\n" + "\n".join(str(f) for f in findings)
        else:
            errors = [f for f in findings if f.severity == "error"]
            assert not errors, "MCP lint errors:\n" + "\n".join(str(f) for f in findings)
        return findings

    return _lint


# -- plain helpers (usable without the fixtures) ----------------------------


def assert_no_breaking(old, new):
    changes = diff_snapshots(old, new)
    breaking = [c for c in changes if c.severity == "breaking"]
    assert not breaking, "breaking MCP schema changes:\n" + "\n".join(str(c) for c in changes)
    return changes


def assert_matches_snapshot(schema, path, update=False):
    import os

    if update or not os.path.exists(path):
        save_snapshot(schema, path)
        return []
    changes = diff_snapshots(load_snapshot(path), schema)
    assert not has_breaking(changes), "breaking MCP schema changes:\n" + "\n".join(
        str(c) for c in changes
    )
    return changes


def assert_no_lint_errors(schema, strict=False):
    findings = lint_schema(schema)
    bad = findings if strict else [f for f in findings if f.severity == "error"]
    assert not bad, "MCP lint findings:\n" + "\n".join(str(f) for f in findings)
    return findings
