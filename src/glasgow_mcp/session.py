"""Device session lifecycle for glasgow-mcp.

One Glasgow per server instance. The session owns the USB connection and
guarantees the device ends in a safe state when it is closed (or the server
shuts down). On open, previously approved supply settings (persisted by
set_voltage) are restored automatically if they have drifted — e.g. after
the E-STOP on close or a power loss — so boards stay powered across agent
sessions without re-calling set_voltage.
"""
from __future__ import annotations

from .safety import GuardedGlasgow, SafetyConfig, _load_supply_state


class GlasgowSession:
    def __init__(self, config: SafetyConfig | None = None):
        self.config = config or SafetyConfig()
        self.device = None            # live GlasgowDevice after open()
        self.guard: GuardedGlasgow | None = None
        self.info: dict | None = None

    @property
    def is_open(self) -> bool:
        return self.device is not None

    async def open(self, serial: str | None = None) -> dict:
        if self.is_open:
            return {"status": "error", "detail": "session already open"}
        # Lazy import so this module (and tests) load without the USB stack.
        from glasgow.hardware.device import GlasgowDevice, GlasgowDeviceError
        try:
            device = await GlasgowDevice.find(serial=serial)
        except GlasgowDeviceError as e:
            return {"status": "error", "detail": str(e)}
        except Exception as e:  # USB stack unavailable, no /dev/bus/usb, ...
            return {"status": "error",
                    "detail": f"cannot enumerate devices: {e}"}
        self.device = device
        self.guard = GuardedGlasgow(device, self.config)
        self.info = {
            "serial": getattr(device, "serial", None),
            "revision": getattr(device, "revision", None),
            "ports": getattr(device, "all_ports", None),
            "measures_current": bool(getattr(device, "measures_current", False)),
            "has_pulls": bool(getattr(device, "has_pulls", False)),
        }
        result = {"status": "ok", **self.info}
        if self.config.state_path:
            restored = {}
            for port, volts in _load_supply_state(self.config.state_path).items():
                try:
                    current = (await self.guard.get_voltage(port))["volts"]
                except Exception:
                    continue
                if abs(current - volts) > 0.15:
                    r = await self.guard.restore_voltage(port, volts)
                    if r.get("status") == "ok":
                        restored[port] = volts
            if restored:
                result["restored"] = restored
        return result

    async def close(self, safe_on_close: bool = True) -> dict:
        if not self.is_open:
            return {"status": "error", "detail": "no device open"}
        safe_error = None
        try:
            if safe_on_close and self.guard is not None:
                await self.guard.safe()
            await self.device.close()
        except Exception as e:  # noqa: BLE001 - device may be wedged;
            safe_error = str(e) or type(e).__name__
            try:
                await self.device.close()
            except Exception:  # noqa: BLE001 - best-effort second attempt
                pass
        finally:
            self.device = None
            self.guard = None
        if safe_error is not None:
            return {"status": "error",
                    "detail": f"device closed, but close sequence failed: "
                              f"{safe_error}"}
        return {"status": "ok", "detail": "device closed"}

    def require(self) -> GuardedGlasgow:
        """Return the guard, or raise (tools map this to a structured error)."""
        if self.guard is None:
            raise RuntimeError("no device open — call device_open first")
        return self.guard
