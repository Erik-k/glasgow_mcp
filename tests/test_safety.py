"""Safety-layer tests: clamps, confirm gates, audit log, auto e-stop.

All headless — the fake device stands in for GlasgowDevice.
"""
import asyncio

from glasgow_mcp.safety import GuardedGlasgow, SafetyConfig

from fake_device import FakeDevice


def run(coro):
    return asyncio.run(coro)


def guard(tmp_path=None, **cfg):
    config = SafetyConfig(audit_path=(str(tmp_path / "audit.jsonl") if tmp_path else None), **cfg)
    dev = FakeDevice()
    return GuardedGlasgow(dev, config), dev


# -- L1 clamps -----------------------------------------------------------------

def test_set_voltage_rejects_above_max():
    g, _ = guard()
    r = run(g.set_voltage("A", 6.0))
    assert r["status"] == "error"


def test_set_voltage_rejects_below_min():
    g, dev = guard()
    r = run(g.set_voltage("A", 1.5))   # below documented 1.8 V floor
    assert r["status"] == "error"
    assert ("set_voltage",) not in [c[0] for c in dev.calls]


def test_set_voltage_off_always_allowed():
    g, dev = guard()
    r = run(g.set_voltage("A", 0.0))
    assert r["status"] == "ok"
    assert ("set_voltage", "A", 0.0) in dev.calls


# -- L2 confirm gates ------------------------------------------------------------

def test_set_voltage_confirm_gate():
    g, dev = guard()
    r = run(g.set_voltage("A", 3.6))          # above confirm_volts=3.3
    assert r["status"] == "risk"
    assert ("set_voltage",) not in [c[0] for c in dev.calls]
    r2 = run(g.set_voltage("A", 3.6, confirm_risk=True))
    assert r2["status"] == "ok" and r2["volts"] == 3.6


def test_set_voltage_under_threshold_no_confirm_needed():
    g, _ = guard()
    r = run(g.set_voltage("A", 3.0))
    assert r["status"] == "ok"


# -- trip current ------------------------------------------------------------------

def test_trip_rejects_above_ina233_max():
    g, dev = guard()
    r = run(g.set_trip_current("A", 0.5))
    assert r["status"] == "error"
    assert ("set_trip",) not in [c[0] for c in dev.calls]


def test_trip_confirm_gate_above_threshold():
    g, _ = guard()
    assert run(g.set_trip_current("A", 0.15))["status"] == "risk"
    assert run(g.set_trip_current("A", 0.15, confirm_risk=True))["status"] == "ok"


def test_disabling_trip_always_requires_confirm():
    g, _ = guard()
    assert run(g.set_trip_current("A", 0.0))["status"] == "risk"
    assert run(g.set_trip_current("A", 0.0, confirm_risk=True))["status"] == "ok"


def test_trip_under_threshold_no_confirm_needed():
    g, _ = guard()
    assert run(g.set_trip_current("A", 0.05))["status"] == "ok"


# -- L3 audit log --------------------------------------------------------------------

def test_audit_log_written(tmp_path):
    g, _ = guard(tmp_path)
    run(g.set_voltage("A", 3.3))
    lines = (tmp_path / "audit.jsonl").read_text().strip().splitlines()
    assert len(lines) == 1
    import json
    entry = json.loads(lines[0])
    assert entry["tool"] == "set_voltage" and entry["args"]["port"] == "A"


# -- L4 auto e-stop ---------------------------------------------------------------------

def test_get_faults_single_port():
    g, dev = guard()
    r = run(g.get_faults("A"))
    assert r["status"] == "ok" and r["port"] == "A" and r["faults"] == "none"
    assert ("get_faults", "A") in dev.calls


def test_get_faults_multi_port_queries_each_port():
    # The real firmware rejects multi-port get_faults; the guard must split.
    g, dev = guard()
    r = run(g.get_faults("AB"))
    assert r["status"] == "ok"
    assert r["ports"] == {"A": "none", "B": "none"}
    assert ("get_faults", "A") in dev.calls and ("get_faults", "B") in dev.calls


def test_fault_triggers_auto_estop():
    g, dev = guard()
    r1 = run(g.set_voltage("A", 3.3))     # no fault yet
    assert r1["status"] == "ok"
    dev.faults = 1                        # simulate latched overcurrent
    r2 = run(g.set_voltage("A", 3.3))
    assert r2["status"] == "fault" and "auto e-stop" in r2["detail"]
    tail = [c[0] for c in dev.calls][-3:]
    assert tail == ["reset_alert", "set_voltage", "clear_faults"]
    # safe() turned all ports off
    assert ("set_voltage", "AB", 0.0) in dev.calls


def test_safe_sequence_order():
    g, dev = guard()
    r = run(g.safe())
    assert r["status"] == "ok"
    tail = [c[0] for c in dev.calls][-3:]
    assert tail == ["reset_alert", "set_voltage", "clear_faults"]


def test_multiport_set_voltage_checks_faults_per_port():
    # set_voltage("AB", ...) must not silently miss faults: the real firmware
    # raises on a multi-port get_faults, which the old code swallowed.
    g, dev = guard()
    dev.faults = 1
    r = run(g.set_voltage("AB", 3.3))
    assert r["status"] == "fault"
    assert "A" in r["detail"] and "B" in r["detail"]
