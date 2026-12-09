"""Safety layer for glasgow-mcp.

Defense in depth over the Glasgow firmware's own protections (hardware
overcurrent trip, voltage-window alerts, EEPROM-persisted per-port voltage
limits):

  L1 clamps     reject requests outside per-port limits before device contact
  L2 policy    high-risk ops require an explicit confirm_risk=true:
               - volts above config.confirm_volts
               - trip current above config.confirm_amps
               - disabling the overcurrent trip (amps == 0) always requires it
  L3 audit     every power-state change + fault appended to a JSONL log
  L4 auto-stop on any fault after an op: run the safe() sequence and report

The firmware remains the authoritative backstop; this layer is what an
LLM-facing server adds. All guarded methods return plain dicts with
"status": "ok" | "risk" | "error" | "fault".
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class PortLimits:
    """Per-port electrical clamps (server-side; firmware enforces its own).

    Defaults match the revC documented I/O standard (1.8-5 V); the firmware
    itself allows 1.65-5.5 V and INA233 saturates at ~327.67 mA.
    """
    min_volts: float = 1.8        # documented lower bound (revC)
    max_volts: float = 5.0        # documented upper bound (firmware allows 5.5)
    max_amps: float = 0.32767     # INA233 representable max; trip clamp


@dataclass
class SafetyConfig:
    limits: PortLimits = field(default_factory=PortLimits)
    confirm_volts: float = 3.3   # above this -> confirm_risk required
    confirm_amps: float = 0.1    # trip current above this -> confirm required
    audit_path: str | None = "audit.jsonl"
    state_path: str | None = "supply_state.json"  # persisted supply settings
    auto_safe_on_fault: bool = True


class AuditLog:
    """Append-only JSONL log.

    Never raises — a logging failure must not block a safety operation.
    """

    def __init__(self, path: str | None):
        self.path = Path(path) if path else None

    def record(self, tool: str, args: dict, result: dict) -> None:
        if self.path is None:
            return
        try:
            entry = {"ts": round(time.time(), 3), "tool": tool, "args": args}
            entry.update(result)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, default=str) + "\n")
        except OSError:
            pass


def _load_supply_state(path) -> dict:
    """Read {port: volts} from the state file; {} on any error."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return {str(k): float(v) for k, v in d.items() if float(v) > 0.0}
    except (OSError, ValueError, TypeError):
        return {}


def _save_supply_state(path, state: dict) -> None:
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)


class GuardedGlasgow:
    """Wraps a GlasgowDevice (duck-typed; tests use a fake) with L1-L4 safety.

    The wrapped object must provide the async GlasgowDevice methods used here:
    set_voltage, get_voltage, measure_voltage, measure_current, mirror_voltage,
    set_trip_current, get_trip_current, set_voltage_limit, get_voltage_limit,
    reset_alert, clear_faults, get_faults — plus an `all_ports` attribute.
    """

    def __init__(self, device, config: SafetyConfig | None = None):
        self.device = device
        self.config = config or SafetyConfig()
        self.audit = AuditLog(self.config.audit_path)

    # -- helpers -------------------------------------------------------------
    @staticmethod
    def _result(status: str, **kw) -> dict:
        d = {"status": status}
        d.update(kw)
        return d

    def _ports_of(self, spec: str) -> list[str]:
        """Expand a port spec into individual port letters.

        The firmware's GET_ALERTS command accepts exactly one port, so
        multi-port specs (e.g. 'AB') must be queried port by port."""
        ports = (getattr(self.device, "all_ports", None) or "ABCD").upper()
        spec = (spec or "").strip().upper()
        if spec in ("", "ALL") or spec == ports:
            return list(ports)
        return [c for c in spec if c in ports]

    async def _check_faults(self, spec: str) -> dict | None:
        """If a fault is latched on any port of `spec`, report it (and auto e-stop)."""
        found: dict[str, str] = {}
        for p in self._ports_of(spec):
            try:
                faults = await self.device.get_faults(p)
            except Exception:
                continue
            if faults:
                found[p] = getattr(faults, "name", str(faults))
        if not found:
            return None
        detail = ("fault(s) on "
                  + ", ".join(f"{p}: {f}" for p, f in found.items()))
        if self.config.auto_safe_on_fault:
            await self.safe()
            detail += " — auto e-stop executed"
        r = self._result("fault", detail=detail)
        self.audit.record("auto_estop", {}, r)
        return r

    # -- power ---------------------------------------------------------------
    async def set_voltage(self, port: str, volts: float, confirm_risk: bool = False) -> dict:
        args = {"port": port, "volts": volts}
        lim = self.config.limits
        if volts != 0.0 and not (lim.min_volts <= volts <= lim.max_volts):
            r = self._result("error", detail=(f"{volts:.3f} V outside clamp "
                                              f"[{lim.min_volts}, {lim.max_volts}]"))
        elif volts > self.config.confirm_volts and not confirm_risk:
            r = self._result("risk", detail=(f"{volts:.3f} V above confirm threshold "
                                             f"{self.config.confirm_volts} V — re-call with confirm_risk=true"))
        else:
            await self.device.set_voltage(port, volts)
            measured = await self.get_voltage(port)   # sense-and-verify
            r = {"status": "ok", "requested_v": volts, **measured}
            f = await self._check_faults(port)
            if f is not None:
                r = f
        self.audit.record("set_voltage", args, r)
        if r.get("status") == "ok":
            self._update_supply_state(port, volts)
        return r

    def _update_supply_state(self, port: str, volts: float) -> None:
        """Persist approved supply settings so device_open can restore them
        after an E-STOP or power loss. Never raises."""
        if self.config.state_path is None:
            return
        try:
            state = _load_supply_state(self.config.state_path)
            if volts == 0.0:
                state.pop(port, None)
            else:
                state[port] = volts
            _save_supply_state(self.config.state_path, state)
        except OSError:
            pass

    async def restore_voltage(self, port: str, volts: float) -> dict:
        """Re-apply a previously approved supply setting after an E-STOP or
        power loss (e.g. across server restarts). Enforces L1 clamps; skips
        the confirm_risk gate because the value was already explicitly set."""
        args = {"port": port, "volts": volts}
        lim = self.config.limits
        if not (lim.min_volts <= volts <= lim.max_volts):
            r = self._result("error",
                             detail=f"saved {volts:.3f} V outside clamp — not restored")
        else:
            await self.device.set_voltage(port, volts)
            measured = await self.get_voltage(port)   # sense-and-verify
            r = {"status": "ok", "restored_v": volts, **measured}
            f = await self._check_faults(port)
            if f is not None:
                r = f
        self.audit.record("supply_restore", args, r)
        return r

    async def get_voltage(self, port: str) -> dict:
        volts = await self.device.get_voltage(port)
        return self._result("ok", port=port, volts=round(volts, 3))

    async def measure(self, port: str) -> dict:
        volts = await self.device.measure_voltage(port)
        amps = await self.device.measure_current(port)
        return self._result("ok", port=port, volts=round(volts, 3),
                            milliamps=round(amps * 1000, 2))

    async def mirror_voltage(self, port: str, sense: str) -> dict:
        """Set `port` to the voltage sensed on `sense` (firmware clamps ±5%)."""
        try:
            s = await self.device.measure_voltage(sense)
        except Exception as e:
            r = self._result("error", detail=f"sense port failed: {e}")
        else:
            lim = self.config.limits
            if not (lim.min_volts <= s <= lim.max_volts):
                r = self._result("error",
                                 detail=f"sensed {s:.3f} V outside clamp — refusing to mirror")
            else:
                await self.device.mirror_voltage(port, sense)
                m = await self.get_voltage(port)
                r = {"status": "ok", "sensed_v": round(s, 3), **m}
        self.audit.record("mirror_voltage", {"port": port, "sense": sense}, r)
        return r

    # -- trip current ---------------------------------------------------------
    async def set_trip_current(self, port: str, amps: float, confirm_risk: bool = False) -> dict:
        args = {"port": port, "amps": amps}
        lim = self.config.limits.max_amps
        if not (0.0 <= amps <= lim):
            r = self._result("error", detail=f"{amps} A outside clamp [0, {lim}]")
        elif amps == 0.0 and not confirm_risk:
            r = self._result("risk",
                             detail="disabling the overcurrent trip — re-call with confirm_risk=true")
        elif amps > self.config.confirm_amps and not confirm_risk:
            r = self._result("risk", detail=(f"{amps} A above confirm threshold "
                                             f"{self.config.confirm_amps} A — re-call with confirm_risk=true"))
        else:
            await self.device.set_trip_current(port, amps)
            back = await self.get_trip_current(port)
            r = {"status": "ok", "requested_a": amps, **back}
        self.audit.record("set_trip_current", args, r)
        return r

    async def get_trip_current(self, port: str) -> dict:
        amps = await self.device.get_trip_current(port)
        return self._result("ok", port=port, milliamps=round(amps * 1000, 2))

    # -- EEPROM voltage limit --------------------------------------------------
    async def set_voltage_limit(self, port: str, volts: float) -> dict:
        args = {"port": port, "volts": volts}
        if not (0.0 <= volts <= self.config.limits.max_volts):
            r = self._result("error",
                             detail=f"{volts} V outside clamp [0, {self.config.limits.max_volts}]")
        else:
            await self.device.set_voltage_limit(port, volts)
            back = await self.get_voltage_limit(port)
            r = {"status": "ok", "requested_v": volts, **back}
        self.audit.record("set_voltage_limit", args, r)
        return r

    async def get_voltage_limit(self, port: str) -> dict:
        volts = await self.device.get_voltage_limit(port)
        return self._result("ok", port=port, limit_v=round(volts, 3))

    # -- faults / e-stop --------------------------------------------------------
    async def get_faults(self, spec: str) -> dict:
        ports = self._ports_of(spec)
        if not ports:
            return self._result("error", detail=f"unknown port spec {spec!r}")
        if len(ports) == 1:
            faults = await self.device.get_faults(ports[0])
            name = getattr(faults, "name", None) or ("none" if not faults else str(faults))
            return self._result("ok", port=ports[0], faults=name)
        # Multi-port spec: firmware only answers one port at a time.
        out: dict[str, str] = {}
        for p in ports:
            faults = await self.device.get_faults(p)
            out[p] = getattr(faults, "name", None) or ("none" if not faults else str(faults))
        return self._result("ok", ports=out)

    async def clear_faults(self, port: str) -> dict:
        await self.device.clear_faults(port)
        r = self._result("ok", port=port)
        self.audit.record("clear_faults", {"port": port}, r)
        return r

    async def safe(self) -> dict:
        """E-STOP sequence (mirrors `glasgow safe`): alerts reset, all supplies
        off, pins high-Z, faults cleared. Always allowed, never gated."""
        await self.device.reset_alert(self.device.all_ports)
        await self.device.set_voltage(self.device.all_ports, 0.0)
        await self.device.clear_faults(self.device.all_ports)
        r = self._result("ok", detail="all ports safe")
        self.audit.record("e_stop", {}, r)
        return r
