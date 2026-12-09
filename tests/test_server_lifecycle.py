"""Full session lifecycle dry-run through the real MCP tool functions (A4).

Drives glasgow_mcp.server's tool callables in-process against FakeDevice —
the exact sequence an agent runs on hardware day:

  device_info -> clamp reject -> risk gate -> confirmed set -> measure ->
  mirror -> trip gates -> LEDs -> e-stop -> close(safe) -> guard errors.

No USB, no hardware; the server module's session is injected with a fake.
"""
import asyncio
import os

os.environ.pop("GLASGOW_MCP_CONFIG", None)  # deterministic defaults below

from glasgow_mcp import server
from glasgow_mcp.safety import GuardedGlasgow, SafetyConfig

from fake_device import FakeDevice


def run(coro):
    return asyncio.run(coro)


def _inject_fake():
    dev = FakeDevice()
    cfg = SafetyConfig(audit_path=None)
    server._session.device = dev
    server._session.guard = GuardedGlasgow(dev, cfg)
    server._session.info = {
        "serial": "FAKE01", "revision": "C3", "ports": "AB",
        "measures_current": True, "has_pulls": True,
    }
    return dev


def _teardown():
    if server._session.is_open:
        run(server._session.close(safe_on_close=False))


def test_full_lifecycle_headless():
    dev = _inject_fake()
    try:
        # 1. first-call convention: identity + active clamps
        r = run(server.device_info())
        assert r["status"] == "ok" and r["ports"] == "AB"
        lim = r["safety"]["limits"]
        assert (lim["min_volts"], lim["max_volts"]) == (1.8, 5.0)

        # 2. L1 clamp: above max volts rejected before device contact
        r = run(server.set_voltage("A", 7.0))
        assert r["status"] == "error" and ("set_voltage",) not in [c[0] for c in dev.calls]

        # 3. L2 risk gate: > confirm_volts without confirm -> structured notice
        r = run(server.set_voltage("A", 4.0))
        assert r["status"] == "risk" and "confirm_risk=true" in r["detail"]

        # 4. confirmed set with sense-and-verify readback
        r = run(server.set_voltage("A", 4.0, confirm_risk=True))
        assert r["status"] == "ok" and r["volts"] == 4.0

        # 5. measure (INA233 stand-in)
        r = run(server.measure("A"))
        assert r["status"] == "ok" and r["volts"] == 4.0 and r["milliamps"] == 12.3

        # 6. mirror B from A's sense (in clamp -> allowed, copies value)
        r = run(server.mirror_voltage("B", "A"))
        assert r["status"] == "ok" and r["sensed_v"] == 4.0
        assert run(server.get_voltage("B"))["volts"] == 4.0

        # 7. faults clear on all ports (multi-port spec -> per-port query)
        r = run(server.get_faults("all"))
        assert r["status"] == "ok" and r["ports"] == {"A": "none", "B": "none"}

        # 8. trip current: clamp, gate, confirmed set + readback
        assert run(server.set_trip_current("A", 0.5))["status"] == "error"
        assert run(server.set_trip_current("A", 0.15))["status"] == "risk"
        r = run(server.set_trip_current("A", 0.15, confirm_risk=True))
        assert r["status"] == "ok" and r["milliamps"] == 100.0

        # 9. EEPROM voltage limit round-trip
        r = run(server.set_voltage_limit("A", 4.5))
        assert r["status"] == "ok" and r["limit_v"] == 4.5

        # 10. status LEDs (T1 stand-in): latch, blink, release
        assert run(server.led_test(on=True))["status"] == "ok"
        r = run(server.led_blink(times=2, period_ms=5))
        assert r["status"] == "ok" and "blinked 2x" in r["detail"]

        # 11. e-stop: every supply off, verified by readback
        r = run(server.e_stop())
        assert r["status"] == "ok"
        assert run(server.get_voltage("A"))["volts"] == 0.0
        assert run(server.get_voltage("B"))["volts"] == 0.0

        # 12. close with safe-on-close; afterwards guard errors are structured
        r = run(server.device_close(safe_on_close=True))
        assert r["status"] == "ok"
        r = run(server.set_voltage("A", 3.3))
        assert r["status"] == "error" and "no device open" in r["detail"]
    finally:
        _teardown()


def test_no_device_guard_is_structured_not_exception():
    # Fresh session (nothing injected) must answer with dicts, not raise.
    server._session.device = None
    server._session.guard = None
    server._session.info = None
    assert run(server.set_voltage("A", 3.3))["status"] == "error"
    assert run(server.e_stop())["status"] == "error"
    assert run(server.measure("A"))["status"] == "error"
