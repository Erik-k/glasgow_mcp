"""glasgow-mcp: MCP server for safe LLM control of the Glasgow Embedded Explorer.

The server wraps the importable `glasgow` Python API (GlasgowDevice + applet
interfaces) rather than shelling out to the CLI, so results are structured
and safety clamping happens in-process before any device contact.

Safety model (see safety.py): firmware hardware trips remain the authoritative
backstop; this package adds server-side clamps, confirm-risk policy gates,
an audit log, and automatic e-stop on faults.
"""

__version__ = "0.1.0"
