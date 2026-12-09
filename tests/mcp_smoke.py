#!/usr/bin/env python3
"""MCP protocol smoke test for glasgow-mcp (headless, non-invasive).

Speaks raw JSON-RPC 2.0 over stdio to a real `glasgow-mcp` subprocess and
verifies the MCP contract WITHOUT touching any hardware:

  initialize      -> serverInfo.name == "glasgow"
  tools/list     -> exactly the tool surface (29 tools)
  set_voltage    -> structured no-device error (guard, not an exception)
  device_info   -> structured no-device error

Optional hardware-day mode (GLASGOW_MCP_SMOKE_TRY_OPEN=1): also calls
device_open; if a Glasgow is found it reads device_info and closes with
safe_on_close=True. No power state is ever changed by this script.

Usage:  .venv/bin/python tests/mcp_smoke.py
Exit code 0 = pass, 1 = fail.
"""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TIMEOUT_S = 20.0

EXPECTED_TOOLS = {
    # session
    "device_list", "device_open", "device_close", "device_info",
    # safety
    "e_stop", "get_faults", "clear_faults",
    # power
    "set_voltage", "get_voltage", "measure", "mirror_voltage",
    # trip current
    "set_trip_current", "get_trip_current",
    # EEPROM voltage limit
    "set_voltage_limit", "get_voltage_limit",
    # status LEDs
    "led_test", "led_blink",
    # FPGA applets (bitstream; built + cached on first use)
    "spi_scan", "spi_transfer", "spi_transfer_gpio",
    "gpio_selftest", "gpio_blink", "gpio_hold",
    "gpio_write", "gpio_read",
    "i2c_probe", "i2c_transfer",
    "uart_capture", "uart_send",
}


class Smoke:
    def __init__(self, proc):
        self.proc = proc
        self._next_id = 0

    def _send(self, msg: dict) -> None:
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _recv_line(self) -> str:
        ready, _, _ = select.select([self.proc.stdout], [], [], TIMEOUT_S)
        if not ready:
            raise TimeoutError("no response from server within timeout")
        line = self.proc.stdout.readline()
        if not line:
            raise EOFError("server closed stdout")
        return line

    def request(self, method: str, params: dict | None = None) -> dict:
        """JSON-RPC request; returns the result (raises on protocol error)."""
        self._next_id += 1
        rid = self._next_id
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)
        resp = json.loads(self._recv_line())
        if "error" in resp:
            raise AssertionError(f"{method}: protocol error {resp['error']}")
        return resp.get("result", {})

    def notify(self, method: str) -> None:
        self._send({"jsonrpc": "2.0", "method": method})

    def call_tool(self, name: str, args: dict | None = None) -> dict:
        """tools/call; returns the tool's structured result dict."""
        res = self.request("tools/call", {"name": name, "arguments": args or {}})
        if res.get("isError"):
            raise AssertionError(f"{name}: tool reported isError")
        sc = res.get("structuredContent")
        if isinstance(sc, dict):
            return sc
        text = (res.get("content") or [{}])[0].get("text", "")
        try:
            d = json.loads(text)
        except json.JSONDecodeError as e:
            raise AssertionError(f"{name}: unparseable result {text!r}") from e
        if not isinstance(d, dict):
            raise AssertionError(f"{name}: expected object, got {d!r}")
        return d


def server_command() -> list[str]:
    exe = REPO / ".venv" / "bin" / "glasgow-mcp"
    if exe.exists():
        return [str(exe)]
    # Fallback: run the module with whatever python is executing this test.
    return [sys.executable, "-c", "from glasgow_mcp.server import main; main()"]


def main() -> int:
    try_open = bool(os.environ.get("GLASGOW_MCP_SMOKE_TRY_OPEN"))
    proc = subprocess.Popen(
        server_command(),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, cwd=REPO,
    )
    s = Smoke(proc)
    failures: list[str] = []

    def check(label: str, fn) -> None:
        try:
            fn()
            print(f"  PASS  {label}")
        except Exception as e:  # noqa: BLE001 - report and continue
            failures.append(label)
            print(f"  FAIL  {label}: {e!r}")

    def step_initialize():
        r = s.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "glasgow-mcp-smoke", "version": "0"},
        })
        assert r["serverInfo"]["name"] == "glasgow", r
        s.notify("notifications/initialized")

    def step_tools_list():
        tools = {t["name"] for t in s.request("tools/list").get("tools", [])}
        missing = EXPECTED_TOOLS - tools
        extra = tools - EXPECTED_TOOLS
        assert not missing, f"missing tools: {sorted(missing)}"
        assert not extra, f"unexpected tools: {sorted(extra)}"

    def step_guard_set_voltage():
        r = s.call_tool("set_voltage", {"port": "A", "volts": 3.3})
        assert r["status"] == "error" and "no device open" in r.get("detail", "")

    def step_guard_device_info():
        r = s.call_tool("device_info")
        assert r["status"] == "error" and "no device open" in r.get("detail", "")

    def step_try_open():
        r = s.call_tool("device_open")
        if r["status"] != "ok":
            raise AssertionError(f"device_open failed: {r['detail']}")
        info = s.call_tool("device_info")
        assert info["status"] == "ok", info
        print(f"    device open: revision={info.get('revision')} "
              f"ports={info.get('ports')} serial={info.get('serial')}")
        c = s.call_tool("device_close", {"safe_on_close": True})
        assert c["status"] == "ok", c

    check("initialize/initialized handshake", step_initialize)
    check(f"tools/list surface ({len(EXPECTED_TOOLS)} tools)", step_tools_list)
    check("set_voltage without session -> structured guard error", step_guard_set_voltage)
    check("device_info without session -> structured guard error", step_guard_device_info)
    if try_open:
        check("device_open + device_info + safe close (TRY_OPEN)", step_try_open)

    proc.stdin.close()
    try:
        proc.wait(timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        failures.append("server did not exit after stdin close")
    else:
        if proc.returncode != 0:
            err = proc.stderr.read()
            failures.append(f"server exited {proc.returncode}: {err[-500:]}")

    print(f"\n{'FAIL' if failures else 'PASS'} — mcp_smoke "
          f"({len(EXPECTED_TOOLS)} tools, try_open={try_open})")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
