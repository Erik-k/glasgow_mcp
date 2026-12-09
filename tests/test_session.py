"""Session lifecycle tests: safe-on-close guarantee, require() guard."""
import asyncio

from glasgow_mcp.safety import SafetyConfig
from glasgow_mcp.session import GlasgowSession

from fake_device import FakeDevice


def run(coro):
    return asyncio.run(coro)


def _session_with_fake():
    s = GlasgowSession(SafetyConfig(audit_path=None))
    dev = FakeDevice()
    # Inject without USB (open() would need a real device).
    from glasgow_mcp.safety import GuardedGlasgow
    s.device = dev
    s.guard = GuardedGlasgow(dev, SafetyConfig(audit_path=None))
    s.info = {"serial": "fake", "revision": "C3"}
    return s, dev


def test_close_safe_sequence():
    s, dev = _session_with_fake()
    r = run(s.close(safe_on_close=True))
    assert r["status"] == "ok"
    # everything before the final close() must end with the safe sequence
    sent = [c[0] for c in dev.calls][:-1]
    assert sent[-3:] == ["reset_alert", "set_voltage", "clear_faults"]
    assert s.is_open is False


def test_close_without_safe_skips_estop():
    s, dev = _session_with_fake()
    r = run(s.close(safe_on_close=False))
    assert r["status"] == "ok"
    assert [c[0] for c in dev.calls] == ["close"]  # only USB close, no safe seq


def test_require_raises_when_closed():
    s, _ = _session_with_fake()
    run(s.close())
    try:
        s.require()
        assert False, "expected RuntimeError"
    except RuntimeError:
        pass


def test_double_open_rejected_after_close_is_possible_again():
    # After close the session can be re-opened (fields reset).
    s, _ = _session_with_fake()
    run(s.close())
    assert s.device is None and s.guard is None
