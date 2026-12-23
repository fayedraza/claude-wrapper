"""Custom MCP servers built for a service's API (Story 4.4).

Claude writes no code: it writes a declarative tool spec (`spec.py`), which
is validated against a strict schema. One fixed FastMCP template
(`template.py`) reads that spec and serves its tools; `build.py` asks for
the spec during planning, writes the server's files and lists its tools.
"""
