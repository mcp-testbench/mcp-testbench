# Changelog

All notable changes to mcp-testbench are documented here.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.4.0] - 2026-12-05

### Added

- Branch-by-branch diffing of `anyOf` / `oneOf` / `allOf` compositions:
  branches are matched across versions and per-branch changes are reported
  with paths such as `tool search.input.anyOf[ref=Config].timeout`, with
  direction-aware breaking / non-breaking classification for branches added
  or removed.
- Legacy SSE resumability: the SSE client tracks event ids and reconnects
  with `Last-Event-ID`, deduplicating replayed events.
- Streamable HTTP session recovery (an expired session is re-initialized)
  and explicit timeouts on both HTTP transports.
- A Docker build workflow that builds the repo `Dockerfile` and smoke-tests
  the stdio server (`initialize` + `tools/list`).
- This changelog.
- Open Graph / Twitter meta tags on all documentation pages.

### Changed

- Documentation: comparison table corrected (mcptest ships 19 lint rules
  as of their 0.3.0; mcp-contract depends on the `mcp` SDK + rich + typer;
  added a "Runs as an MCP server" row), the annotation-hint parity claim
  softened to match the routing classification, and a "Tested against real
  servers" section added (7 official MCP reference servers, 60 tools,
  0 lint errors / 110 warnings).
- PyPI project URLs now point at the documentation site (Homepage /
  Documentation), the public source repository (Source) and its issue
  tracker (Issues).
- Official MCP Registry description rewritten to name breaking-change and
  tool-poisoning checks.
- `llms.txt` Docs section now uses the conventional markdown link list
  with absolute URLs.

## [0.3.1] - 2026-12-05

### Added

- The MCP Registry ownership marker
  (`<!-- mcp-name: io.github.mcp-testbench/mcp-testbench -->`) as the first
  line of the README, so the registry can verify PyPI package ownership.

### Changed

- `server.json` migrated to the 2025-12-11 registry schema.

## [0.3.0] - 2026-12-05

### Added

- MCP server mode: `mcp-testbench serve` runs mcp-testbench itself as a
  stdio MCP server. Three safe tools are always on (`lint_definition`,
  `diff_definitions`, `validate_snapshot` -- they analyze definitions
  passed as JSON and never execute code); three live tools
  (`inspect_server`, `lint_server`, `check_server`) are registered only
  with `--allow-live`.
- `server.json` for the Official MCP Registry and a `Dockerfile` that
  installs the package from PyPI and serves it.
- Documentation page for the server mode.

### Fixed

- Lint rule count corrected to 22 everywhere (earlier branding said 21;
  the enumerated catalogue always had 22 rule ids).

## [0.2.0] - 2026-12-05

### Added

- Streamable HTTP and legacy SSE transports (stdio was the only transport
  in 0.1.0).
- Deep diff: local `$ref` resolution, recursive nested diffing with dotted
  paths, direction-aware input vs output rules, and annotation-hint flips.
- The `lint` command with a rule catalogue covering tools, prompts and
  resources, including tool-poisoning / instruction-injection patterns.
- Structured-content replay expectations (`expect.structured`,
  `expect.json_path`).

[0.4.0]: https://github.com/mcp-testbench/mcp-testbench/releases/tag/v0.4.0
[0.3.1]: https://github.com/mcp-testbench/mcp-testbench/releases/tag/v0.3.1
[0.3.0]: https://github.com/mcp-testbench/mcp-testbench/releases/tag/v0.3.0
[0.2.0]: https://github.com/mcp-testbench/mcp-testbench/releases/tag/v0.2.0
