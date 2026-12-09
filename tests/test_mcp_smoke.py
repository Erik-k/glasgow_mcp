"""Pytest wrapper: run the MCP stdio smoke test against a real subprocess."""
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_mcp_stdio_contract():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GLASGOW_MCP")}
    p = subprocess.run(
        [sys.executable, str(REPO / "tests" / "mcp_smoke.py")],
        capture_output=True, text=True, timeout=120, env=env, cwd=REPO,
    )
    assert p.returncode == 0, f"smoke test failed:\n{p.stdout}\n{p.stderr}"
