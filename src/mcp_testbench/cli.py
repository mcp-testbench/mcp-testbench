"""mcp-testbench command line.

A server is given in one of three ways:

a command after ``--`` (stdio)::

    mcp-testbench snapshot -o snap.json -- python my_server.py
    mcp-testbench check snap.json -- python my_server.py
    mcp-testbench replay calls.jsonl -- python my_server.py
    mcp-testbench lint -- python my_server.py

a URL (Streamable HTTP; legacy SSE with ``--sse``)::

    mcp-testbench inspect --url http://localhost:8000/mcp
    mcp-testbench check snap.json --url https://example.com/mcp --header "Authorization: Bearer X"
    mcp-testbench replay calls.jsonl --url http://localhost:8000/mcp

or an offline JSON definition (no live server needed)::

    mcp-testbench inspect --definition server.json
    mcp-testbench check snap.json --definition server.json
    mcp-testbench lint --definition server.json

It is also an MCP server itself (stdio, safe tools on by default)::

    mcp-testbench serve                 # lint/diff/validate tools, no execution
    mcp-testbench serve --allow-live    # + live inspect/lint/check tools
"""

from __future__ import annotations

import argparse
import json
import sys

from .client import HTTPClient, MCPClient, MCPError, SSEClient, parse_headers
from .diff import diff_snapshots, has_breaking
from .lint import has_lint_errors, lint_schema
from .replay import replay_file
from .schema import fetch_schema, load_definition, load_snapshot, save_snapshot


def _headers(args):
    try:
        return parse_headers(getattr(args, "header", None) or [])
    except MCPError as exc:
        raise SystemExit(str(exc))


def _make_client(args):
    """A started-client context manager for the configured live source."""
    if getattr(args, "url", None):
        cls = SSEClient if getattr(args, "sse", False) else HTTPClient
        return cls(args.url, headers=_headers(args))
    if not getattr(args, "server", None):
        raise SystemExit("give a server command after -- , --url URL, or --definition FILE")
    return MCPClient(args.server)


def _get_schema(args):
    if getattr(args, "definition", None):
        return load_definition(args.definition)
    with _make_client(args) as client:
        return fetch_schema(client)


def _print_changes(changes):
    if not changes:
        print("no changes")
        return
    for change in changes:
        print(str(change))
    breaking = sum(1 for c in changes if c.severity == "breaking")
    print(f"{len(changes)} change(s), {breaking} breaking")


def _add_source(p):
    p.add_argument("--definition", help="offline JSON server definition / snapshot file")
    p.add_argument("--url", help="Streamable HTTP (or, with --sse, legacy SSE) MCP server URL")
    p.add_argument("--sse", action="store_true",
                   help="use the legacy SSE transport for --url")
    p.add_argument("--header", action="append", default=[],
                   help='extra HTTP header, e.g. --header "Authorization: Bearer X" (repeatable)')
    p.add_argument("server", nargs="*", help="server command, after --")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="mcp-testbench")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("inspect", help="print tools/prompts/resources as JSON")
    _add_source(p)

    p = sub.add_parser("snapshot", help="capture a server schema snapshot")
    p.add_argument("-o", "--output", required=True)
    _add_source(p)

    for name in ("check", "diff"):
        p = sub.add_parser(name, help="compare a server against a snapshot; exit 1 on breaking")
        p.add_argument("snapshot")
        _add_source(p)

    p = sub.add_parser("replay", help="replay a JSONL file of recorded tool calls")
    p.add_argument("calls")
    _add_source(p)

    p = sub.add_parser("lint", help="lint a server schema; exit 1 on errors (--strict: also warnings)")
    p.add_argument("--strict", action="store_true", help="fail on warnings as well as errors")
    _add_source(p)

    p = sub.add_parser("serve", help="run the mcp-testbench MCP server over stdio")
    p.add_argument("--allow-live", action="store_true",
                   help="also register live tools that execute a user-supplied "
                        "server command or connect to a user-supplied URL "
                        "(off by default)")

    args = parser.parse_args(argv)
    # argparse keeps a leading "--" in the positional; drop it.
    if getattr(args, "server", None) and args.server[:1] == ["--"]:
        args.server = args.server[1:]

    try:
        if args.command == "serve":
            from .server import serve_stdio

            return serve_stdio(allow_live=args.allow_live)
        if args.command == "inspect":
            print(json.dumps(_get_schema(args), indent=2, sort_keys=True))
            return 0
        if args.command == "snapshot":
            snap = _get_schema(args)
            save_snapshot(snap, args.output)
            print(
                f"wrote {args.output}: {len(snap['tools'])} tool(s), "
                f"{len(snap['prompts'])} prompt(s), {len(snap['resources'])} resource(s)"
            )
            return 0
        if args.command in ("check", "diff"):
            old = load_snapshot(args.snapshot)
            new = _get_schema(args)
            changes = diff_snapshots(old, new)
            _print_changes(changes)
            return 1 if has_breaking(changes) else 0
        if args.command == "lint":
            findings = lint_schema(_get_schema(args))
            for finding in findings:
                print(str(finding))
            errors = sum(1 for f in findings if f.severity == "error")
            warnings = sum(1 for f in findings if f.severity == "warning")
            print(f"{len(findings)} lint finding(s): {errors} error(s), {warnings} warning(s)")
            if errors or (args.strict and warnings):
                return 1
            return 0
        if args.command == "replay":
            if args.definition:
                raise SystemExit("replay needs a live server (it calls tools); --definition cannot be used")
            with _make_client(args) as client:
                results = replay_file(client, args.calls)
            failed = 0
            for r in results:
                status = "PASS" if r.passed else "FAIL"
                if not r.passed:
                    failed += 1
                print(f"{status} {r.tool} {r.arguments} {r.detail}")
            print(f"{len(results) - failed}/{len(results)} replayed call(s) passed")
            return 1 if failed else 0
    except MCPError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
