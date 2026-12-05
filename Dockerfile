# mcp-testbench as an MCP server, for registry / directory scanning
# (Glama, Smithery) and container installs.
#
# Installs the published package from PyPI. The 0.4.0 pin resolves once
# mcp-testbench 0.4.0 is published to PyPI; to test this image before
# that, build a wheel locally and change the install line to copy and
# install the wheel instead.
FROM python:3.12-slim

RUN pip install --no-cache-dir mcp-testbench==0.4.0

ENTRYPOINT ["mcp-testbench", "serve"]
