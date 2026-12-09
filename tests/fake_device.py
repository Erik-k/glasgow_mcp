"""Duck-typed fake of GlasgowDevice for headless tests."""


class FakeDevice:
    all_ports = "AB"

    def __init__(self):
        self.calls: list[tuple] = []
        self._v: dict[str, float] = {}
        self._vlim: float = 5.0
        self.faults = 0

    # -- power -------------------------------------------------------------
    async def set_voltage(self, spec, volts):
        self.calls.append(("set_voltage", spec, float(volts)))
        # A multi-port spec (e.g. "AB") affects every named port.
        ports = [p for p in ("A", "B") if p in spec] or list(spec)
        for p in ports:
            self._v[p] = float(volts)

    async def get_voltage(self, spec):
        return self._v.get(spec, 0.0)

    async def measure_voltage(self, spec):
        return self._v.get(spec, 0.0)

    async def measure_current(self, spec):
        return 0.0123

    # -- trip ---------------------------------------------------------------
    async def set_trip_current(self, spec, amps):
        self.calls.append(("set_trip", spec, float(amps)))

    async def get_trip_current(self, spec):
        return 0.1

    # -- EEPROM limit ---------------------------------------------------------
    async def set_voltage_limit(self, spec, volts):
        self.calls.append(("vlimit", spec, float(volts)))
        self._vlim = float(volts)

    async def get_voltage_limit(self, spec):
        return self._vlim

    # -- faults / e-stop -------------------------------------------------------
    async def reset_alert(self, spec):
        self.calls.append(("reset_alert", spec))

    async def clear_faults(self, spec, alerts=None):
        self.faults = 0
        self.calls.append(("clear_faults", spec))

    async def get_faults(self, spec):
        # Mirrors the real firmware: GET_ALERTS accepts exactly one port.
        if len(str(spec)) != 1:
            raise ValueError("exactly one I/O port may be specified for this operation")
        self.calls.append(("get_faults", spec))
        return self.faults

    # -- mirror / test LEDs (firmware-level stand-ins) -------------------------
    async def mirror_voltage(self, port, sense):
        self.calls.append(("mirror", port, sense))
        self._v[port] = self._v.get(sense, 0.0)

    async def _test_leds(self, on, state):
        self.calls.append(("_test_leds", bool(on), int(state)))

    # -- lifecycle -------------------------------------------------------------
    async def close(self):
        self.calls.append(("close",))
