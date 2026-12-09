"""In-process FPGA applet execution for MCP tools.

Wraps glasgow's HardwareAssembly + applet framework so MCP tools can run
bitstream-based interfaces (SPI, later JTAG/I2C/UART) without spawning the
CLI as a subprocess. Bitstreams are built once per pin configuration and
cached by glasgow itself in ~/.cache/GlasgowEmbedded/bitstreams/, keyed by
a hash of the design — so repeated calls with the same pins are instant,
and glasgow skips the USB download entirely when the device already has a
matching bitstream ID.

One runner per server process; it keeps the active bitstream loaded on the
device between calls. Management-interface operations (voltage, faults,
LEDs) keep working while an applet is loaded — they live in the FX2 and are
independent of the FPGA gateware.

Supply re-assertion: newer Glasgow firmware (API >= 9, e.g. git 87066f840)
drops port supplies when a new bitstream is flashed. The stock CLI
compensates by re-applying its -V spec as part of start(); this runner does
the same using the persisted, user-approved supply state (see
SafetyConfig.state_path), so applet tools keep working across fresh
downloads without asking for fresh confirmations.
"""
from __future__ import annotations

import logging
import types

log = logging.getLogger(__name__)


class _I2C:
    """Open-drain I2C bit-bang over a JTAGPinoutInterface.

    Glasgow pins are push-pull, so open-drain is emulated: "high" = released
    (the board's pull-up brings the line high), "low" = actively driven low.
    Every transition goes through `_edge`, which sets both lines in one FPGA
    command; sequences are written so only one line changes at a time, keeping
    all transitions legal I2C (SDA may change while SCL is low, except the
    explicit START/STOP edges)."""

    def __init__(self, iface, sda: int, scl: int):
        self.iface = iface
        self.sda = sda
        self.scl = scl
        self._sda = True   # assume released/high (board pull-up)

    async def _edge(self, sda: bool, scl: bool):
        """Drive the lines to (sda, scl); high = released to the pull-up."""
        mask = 0
        if not sda:
            mask |= 1 << self.sda
        if not scl:
            mask |= 1 << self.scl
        await self.iface.set_o(0)
        await self.iface.set_oe(mask & 0xFFFF)
        # Pace: the jtag_pinout applet only guarantees a get_i() sees the new
        # state after one wait() period; without it, reads sample the previous
        # edge (verified live). Same contract _spi_xfer_gpio follows.
        await self.iface.wait()

    async def start(self):
        # Works from any state: park SCL low, release SDA (rises while SCL is
        # low — legal), raise SCL with SDA already high (no SDA edge during
        # SCL-high → not a STOP), then pull SDA down under SCL-high = START.
        await self._edge(self._sda, False)
        await self._edge(True, False)
        self._sda = True
        await self._edge(True, True)
        await self._edge(False, True)   # SDA falls while SCL high: START
        self._sda = False

    async def stop(self):
        # Park SCL low, drive SDA low (legal), raise SCL with SDA held low
        # (no SDA edge during SCL-high → not a START), release SDA under
        # SCL-high: SDA rises while SCL high = STOP.
        await self._edge(self._sda, False)
        await self._edge(False, False)
        self._sda = False
        await self._edge(False, True)
        await self._edge(True, True)    # SDA rises while SCL high: STOP
        self._sda = True

    async def _xfer_byte(self, value: int) -> bool:
        """Clock out 8 bits MSB-first; return the slave's ACK (True=ack)."""
        for b in range(7, -1, -1):
            bit = ((value >> b) & 1) == 1
            await self._edge(self._sda, False)      # ensure SCL low
            if bit != self._sda:
                await self._edge(bit, False)        # set SDA while SCL low
                self._sda = bit
            await self._edge(self._sda, True)       # rising edge; slave samples
        # ACK phase: release SDA (slave owns it), one more clock, sample.
        await self._edge(self._sda, False)          # ensure SCL low
        await self._edge(True, False)               # release SDA while SCL low
        self._sda = True
        await self._edge(True, True)                # 9th rising edge
        ack = ((await self.iface.get_i() >> self.sda) & 1) == 0
        await self._edge(self._sda, False)          # SCL low (SDA released)
        return ack

    async def _rbyte(self, ack: bool) -> int:
        """Clock in 8 bits MSB-first; send master ACK (ack=True) or NACK."""
        await self._edge(self._sda, False)          # ensure SCL low
        await self._edge(True, False)               # release SDA; slave drives data
        self._sda = True
        value = 0
        for _ in range(8):
            await self._edge(True, False)           # ensure SCL low (slave updates)
            await self._edge(True, True)            # rising edge; sample while high
            bit = (await self.iface.get_i() >> self.sda) & 1
            value = (value << 1) | bit
        # Master ACK/NACK: drive SDA low (ack) or release it (nack), clock out.
        await self._edge(self._sda, False)          # SCL falls; slave releases SDA
        lvl = not ack                               # True=release(NACK), False=drive(ACK)
        await self._edge(lvl, False)
        self._sda = lvl
        await self._edge(lvl, True)                 # 9th clock; slave samples us
        await self._edge(lvl, False)                # SCL low
        return value

    async def xfer(self, addr: int, write_data: bytes = b"", read_count: int = 0):
        """One transaction: START, addr+W, [write], [repeated START, addr+R,
        read]. Returns (addr_ack, rx_bytes)."""
        await self.start()
        if not await self._xfer_byte((addr << 1) | 0x00):
            await self.stop()
            return False, b""
        for byte in write_data:
            if not await self._xfer_byte(byte):
                break
        rx = bytearray()
        if read_count > 0:
            # Repeated START from the post-ACK state (SCL low, SDA released):
            # raise SCL with SDA high (not a STOP), then pull SDA down.
            await self._edge(True, True)
            await self._edge(False, True)           # repeated START
            self._sda = False
            if await self._xfer_byte((addr << 1) | 0x01):
                for i in range(read_count):
                    rx.append(await self._rbyte(ack=(i == read_count - 1)))
        await self.stop()
        return True, bytes(rx)


class AppletRunner:
    """Runs FPGA applets on an already-open GlasgowDevice."""

    def __init__(self, device, state_path=None):
        self._device = device
        self._state_path = state_path  # persisted approved supply voltages
        self._assembly = None
        self._spi_key = None   # pin map of the loaded SPI bitstream
        self._spi_applet = None
        self._gpio_key = None  # pin list of the loaded raw-GPIO (jtag_pinout) bitstream
        self._gpio_iface = None
        self._uart_key = None  # (rx, tx) pins of the loaded UART bitstream
        self._uart_iface = None
        self._uart_applet = None

    @property
    def device(self):
        return self._device

    async def _reassert_supply(self) -> None:
        """Re-apply approved supply voltages after a bitstream load.

        Best-effort: the state file only ever contains values that passed all
        safety gates, so re-applying them makes no new risk decisions. A
        failure here is not fatal — the next guarded measurement will surface
        a real fault."""
        if not self._state_path:
            return
        from .safety import _load_supply_state
        try:
            state = _load_supply_state(self._state_path)
        except Exception as e:  # unreadable state file: nothing to re-apply
            log.warning("supply re-assert skipped (no state): %s", e)
            return
        for port, volts in state.items():
            try:
                await self._device.set_voltage(port, float(volts))
                log.info("re-asserted supply after bitstream load: %s=%.1f V",
                         port, float(volts))
            except Exception as e:
                log.warning("supply re-assert failed for %s: %s", port, e)

    async def _stop_assembly(self) -> None:
        if self._assembly is not None:
            try:
                await self._assembly.stop()
            except Exception:
                pass  # best-effort; management interface stays usable
            self._assembly = None
            self._spi_key = None
            self._spi_applet = None
            self._gpio_key = None
            self._gpio_iface = None
            self._uart_key = None
            self._uart_iface = None
            self._uart_applet = None

    async def spi_transfer(self, cs: str, sck: str, mosi: str, miso: str,
                           data_groups: list[bytes], mode: int = 0,
                           freq_khz: int = 100) -> list[bytes]:
        """Exchange each byte group as one CS-selected SPI transaction.

        Pins are named like 'A2' or 'B5'. First call with a given pin map
        builds the bitstream (yosys + nextpnr; can take minutes on slow
        hosts) and downloads it; later calls reuse the cached design.
        """
        from glasgow.abstract import GlasgowPin
        from glasgow.hardware.assembly import HardwareAssembly
        from glasgow.applet.interface.spi_controller import SPIControllerApplet

        key = (cs.upper(), sck.upper(), mosi.upper(), miso.upper())
        if self._spi_applet is None or self._spi_key != key:
            await self._stop_assembly()
            assembly = HardwareAssembly(device=self._device)
            pins = {name: GlasgowPin.parse(pin)[0] for name, pin in (
                ("cs", cs), ("sck", sck), ("copi", mosi), ("cipo", miso))}
            applet = SPIControllerApplet(assembly)
            args = types.SimpleNamespace(voltage={}, mode=mode,
                                         frequency=freq_khz, **pins)
            applet.build(args)
            await assembly.start(self._device)  # build (cached) + download
            await self._reassert_supply()       # firmware drops supplies on flash
            await applet.setup(args)            # SPI mode + clock
            self._assembly = assembly
            self._spi_key = key
            self._spi_applet = applet

        results: list[bytes] = []
        for tx in data_groups:
            async with self._spi_applet.spi_iface.select():
                rx = await self._spi_applet.spi_iface.exchange(tx)
            results.append(bytes(rx))
        return results

    # ------------------------------------------------------------------
    # Raw GPIO access (jtag_pinout applet) for bit-banged protocol probing.
    # One bitstream per pin *set*; roles are assigned in software, so all
    # role permutations can be tried without rebuilding.
    # ------------------------------------------------------------------

    async def _ensure_gpio(self, pin_names: list[str], frequency: int = 10):
        """Load the jtag_pinout bitstream for the given pins; return its iface.

        `frequency` is in kHz (matches the stock CLI, which multiplies by
        1000 before handing it to the applet); wait() then lasts one period,
        e.g. 10 kHz -> 100 us, pacing bit-banged protocols like I2C standard
        mode."""
        from glasgow.abstract import GlasgowPin
        from glasgow.hardware.assembly import HardwareAssembly
        from glasgow.applet.interface.jtag_pinout import JTAGPinoutApplet

        key = tuple(p.upper() for p in pin_names) + (frequency,)
        if self._gpio_key != key:
            await self._stop_assembly()
            assembly = HardwareAssembly(device=self._device)
            pins = tuple(GlasgowPin.parse(p)[0] for p in pin_names)
            applet = JTAGPinoutApplet(assembly)
            # The applet expects Hz; the stock CLI passes kHz*1000.
            args = types.SimpleNamespace(voltage={}, pins=pins,
                                         frequency=frequency * 1000)
            applet.build(args)
            await assembly.start(self._device)  # build (cached) + download
            await self._reassert_supply()       # firmware drops supplies on flash
            self._assembly = assembly
            self._gpio_key = key
            self._gpio_iface = applet.jtag_iface
        return self._gpio_iface

    async def _spi_xfer_gpio(self, iface, cs: int, sck: int, mosi: int,
                             miso: int, data: bytes) -> bytes:
        """Bit-bang one CS-selected SPI transaction (mode 0) over raw GPIO.

        Pin roles are bit indices into the loaded pin set; unassigned pins
        stay high-Z. Returns the received bytes."""
        oe = (1 << cs) | (1 << sck) | (1 << mosi)

        def word(cs_l=0, sck_l=0, mosi_l=0):
            w = 0
            if cs_l:
                w |= 1 << cs
            if sck_l:
                w |= 1 << sck
            if mosi_l:
                w |= 1 << mosi
            return w

        await iface.set_o(word())          # outputs low before enabling OE
        await iface.set_oe(oe)             # miso + unused pins stay high-Z
        await iface.wait()
        await iface.set_o(word(cs_l=1))    # CS idle high
        await iface.wait()
        await iface.set_o(word(cs_l=0))    # assert CS
        await iface.wait()
        rx = bytearray(len(data))
        for i, byte in enumerate(data):
            for b in range(7, -1, -1):
                bit = (byte >> b) & 1
                await iface.set_o(word(cs_l=0, sck_l=0, mosi_l=bit))
                await iface.wait()
                await iface.set_o(word(cs_l=0, sck_l=1, mosi_l=bit))  # rising edge
                await iface.wait()                                    # settle before sampling
                rx[i] |= (((await iface.get_i()) >> miso) & 1) << b   # sample MISO
                await iface.set_o(word(cs_l=0, sck_l=0, mosi_l=bit))  # falling edge
                await iface.wait()
        await iface.set_o(word(cs_l=1))    # deassert CS
        await iface.wait()
        return bytes(rx)

    async def spi_scan(self, pin_names: list[str], hint: dict | None = None) -> dict:
        """Brute-force every assignment of cs/sck/mosi/miso to distinct pins.

        For each combo that gets any response off constant-high MISO (RDSR),
        verifies with a write/read pattern at address 0. If nothing responds,
        runs the full pattern test on every combo before declaring no sign of
        life (guards against a device whose status register reads 0xFF)."""
        import itertools

        iface = await self._ensure_gpio(pin_names)
        n = len(pin_names)
        if not 4 <= n <= 16:
            raise ValueError("spi_scan needs 4-16 pins")

        roles = ("cs", "sck", "mosi", "miso")
        combos = list(itertools.permutations(range(n), 4))
        if hint:
            def score(perm):
                return sum(1 for role, bit in zip(roles, perm)
                           if str(hint.get(role, "")).upper() == pin_names[bit].upper())
            combos.sort(key=score, reverse=True)

        write0 = bytes([0x02, 0x00, 0x00, 0xA5, 0xA5])   # WRITE addr 0 <- A5A5
        read0 = bytes([0x03, 0x00, 0x00, 0xFF, 0xFF])    # READ  addr 0

        def combo_name(perm):
            return {role: pin_names[bit] for role, bit in zip(roles, perm)}

        definitive = None
        weak_hits = []
        for perm in combos:
            cs, sck, mosi, miso = perm
            rdsr = await self._spi_xfer_gpio(iface, cs, sck, mosi, miso,
                                             bytes([0x05, 0x00]))
            if rdsr[0] == 0xFF and rdsr[1] == 0xFF:
                continue  # no sign of life on this MISO pin
            entry = {**combo_name(perm), "rdsr_rx": rdsr.hex()}
            await self._spi_xfer_gpio(iface, cs, sck, mosi, miso, write0)
            rb = await self._spi_xfer_gpio(iface, cs, sck, mosi, miso, read0)
            entry["readback"] = rb.hex()
            if rb[3:5] == b"\xa5\xa5":
                entry["match"] = True
                definitive = entry
                break
            entry["match"] = False
            weak_hits.append(entry)

        if definitive is None and not weak_hits:
            # Exhaustive fallback: full pattern test on every combo.
            for perm in combos:
                cs, sck, mosi, miso = perm
                await self._spi_xfer_gpio(iface, cs, sck, mosi, miso, write0)
                rb = await self._spi_xfer_gpio(iface, cs, sck, mosi, miso, read0)
                if rb[3:5] == b"\xa5\xa5":
                    definitive = {**combo_name(perm), "readback": rb.hex(),
                                   "match": True}
                    break

        return {"status": "ok", "combos_tested": len(combos),
                "definitive": definitive, "weak_hits": weak_hits}

    async def spi_transfer_gpio(self, cs: str, sck: str, mosi: str, miso: str,
                                data_groups: list[bytes]) -> list[bytes]:
        """spi_transfer over raw GPIO bit-banging (jtag_pinout bitstream).

        Slower than the hardware SPI applet but independent of it; used to
        cross-check the spi_controller path pin by pin."""
        from glasgow.abstract import GlasgowPin

        names = [cs, sck, mosi, miso]
        iface = await self._ensure_gpio(names)
        bit_of = {GlasgowPin.parse(p)[0]: i for i, p in enumerate(names)}
        results = []
        for tx in data_groups:
            rx = await self._spi_xfer_gpio(iface,
                bit_of[GlasgowPin.parse(cs)[0]], bit_of[GlasgowPin.parse(sck)[0]],
                bit_of[GlasgowPin.parse(mosi)[0]], bit_of[GlasgowPin.parse(miso)[0]],
                tx)
            results.append(bytes(rx))
        return results

    async def gpio_write(self, pin: str, level: bool,
                         pins: list[str] | None = None) -> dict:
        """Drive a GPIO pin at one fixed level and leave it driven.

        The drive persists until e_stop / device_close (both high-Z all
        ports) or another gpio_* call on the same bitstream. `pins` is the
        full wired set, as with gpio_blink."""
        names = [p.upper() for p in (pins or ["A0", "A1", "A2", "A3"])]
        if pin.upper() not in names:
            names.append(pin.upper())
        iface = await self._ensure_gpio(names)
        idx = {n: i for i, n in enumerate(names)}[pin.upper()]
        bit = 1 << idx
        # set the output value before enabling OE (no glitch pulse)
        await iface.set_o(bit if level else 0)
        await iface.set_oe(bit)
        return {"status": "ok", "pin": pin.upper(), "level": bool(level),
                "note": "pin stays driven until e_stop/device_close or another gpio_* call"}

    async def gpio_read(self, pins: list[str]) -> dict:
        """Read the current logic level of each listed pin (input path).

        `pins` is the full wired set for this bitstream; levels are reported
        per pin. A driven pin reads back its own drive state."""
        names = [p.upper() for p in pins]
        iface = await self._ensure_gpio(names)
        idx = {n: i for i, n in enumerate(names)}
        await iface.wait()   # let any pending writes settle before sampling
        state = await iface.get_i()
        return {"status": "ok",
                "levels": {n: bool((state >> i) & 1) for n, i in idx.items()}}

    async def gpio_blink(self, pin: str = "A4", cycles: int = 5,
                         period_ms: float = 500.0,
                         pins: list[str] | None = None) -> dict:
        """Blink a GPIO pin: HIGH for half the period, LOW for half, `cycles`
        times. Measures port voltage/current at the midpoint of every phase so
        an LED's polarity and load are visible electrically as well as visually.
        Leaves the pin high-Z when done."""
        import asyncio

        names = [p.upper() for p in (pins or ["A0", "A1", "A2", "A3"])]
        if pin.upper() not in names:
            names.append(pin.upper())
        iface = await self._ensure_gpio(names)
        idx = {n: i for i, n in enumerate(names)}[pin.upper()]
        bit = 1 << idx
        port = pin.upper()[0]
        half_s = period_ms / 2000.0
        phases: list[dict] = []

        async def drive(level: bool):
            # set the output value before enabling OE (no glitch pulse)
            await iface.set_o(bit if level else 0)
            await iface.set_oe(bit)

        async def sample(tag: str):
            volts = await self._device.measure_voltage(port)
            amps = await self._device.measure_current(port)
            phases.append({"phase": tag, "volts": round(volts, 3),
                           "milliamps": round(amps * 1000, 2)})

        # baseline with the pin high-Z
        await iface.set_o(0)
        await iface.set_oe(0)
        await asyncio.sleep(0.05)
        await sample("idle")

        for i in range(cycles):
            await drive(True)
            await asyncio.sleep(half_s / 2)
            await sample(f"c{i}_high")
            await asyncio.sleep(half_s / 2)
            await drive(False)
            await asyncio.sleep(half_s / 2)
            await sample(f"c{i}_low")
            await asyncio.sleep(half_s / 2)

        # leave the pin high-Z
        await iface.set_o(0)
        await iface.set_oe(0)
        return {"status": "ok", "pin": pin.upper(), "cycles": cycles,
                "period_ms": period_ms, "phases": phases}

    async def gpio_hold(self, pin: str = "A4", level: bool = True,
                        duration_s: float = 3.0, interval_ms: float = 500.0,
                        pins: list[str] | None = None) -> dict:
        """Drive a GPIO pin at one fixed level for `duration_s`, sampling port
        voltage/current every `interval_ms` — sustained-load measurement (e.g.
        LED current in one polarity). Leaves the pin high-Z when done."""
        import asyncio

        names = [p.upper() for p in (pins or ["A0", "A1", "A2", "A3"])]
        if pin.upper() not in names:
            names.append(pin.upper())
        iface = await self._ensure_gpio(names)
        idx = {n: i for i, n in enumerate(names)}[pin.upper()]
        bit = 1 << idx
        port = pin.upper()[0]
        interval_s = interval_ms / 1000.0
        samples: list[dict] = []

        async def sample(tag: str):
            volts = await self._device.measure_voltage(port)
            amps = await self._device.measure_current(port)
            samples.append({"t": tag, "volts": round(volts, 3),
                            "milliamps": round(amps * 1000, 2)})

        # baseline with the pin high-Z
        await iface.set_o(0)
        await iface.set_oe(0)
        await asyncio.sleep(0.05)
        await sample("idle")

        await iface.set_o(bit if level else 0)
        await iface.set_oe(bit)
        t = 0.0
        while t < duration_s:
            step = min(interval_s, duration_s - t)
            await asyncio.sleep(step / 2)
            await sample(f"t{t + step / 2:.1f}")
            t += step

        # leave the pin high-Z
        await iface.set_o(0)
        await iface.set_oe(0)
        return {"status": "ok", "pin": pin.upper(), "level": level,
                "duration_s": duration_s, "samples": samples}

    async def gpio_selftest(self, pin_names: list[str]) -> dict:
        """Drive each pin high then low and read it back; verifies the raw
        GPIO output-enable/input path per pin (catches a broken OE or GetI
        before trusting scan results)."""
        iface = await self._ensure_gpio(pin_names)
        results = {}
        for i, name in enumerate(pin_names):
            bit = 1 << i
            ok = True
            for level in (1, 0):
                await iface.set_o(bit if level else 0)
                await iface.set_oe(bit)
                await iface.wait()
                got = (await iface.get_i()) & bit
                if bool(got) != bool(level):
                    ok = False
            results[name] = "ok" if ok else "fail"
        await iface.set_o(0)   # leave all pins high-Z, outputs low
        await iface.set_oe(0)
        return {"status": "ok", "pins": results}

    async def i2c_probe(self, sda_pin: str = "A0", scl_pin: str = "A1") -> dict:
        """Blind I2C bus scan + ID readout. Tries both SDA/SCL orientations,
        scans all 112 valid 7-bit addresses (address+W only, like i2cdetect),
        then attempts generic ID reads on every responder: sequential read,
        random read with 1-byte and 2-byte pointers at 0, and the AT24Cxx
        device-ID register at 0xAD. Returns responders + raw read bytes per
        address; interpretation is left to the caller."""
        names = []
        for p in (sda_pin.upper(), scl_pin.upper()):
            if p not in names:
                names.append(p)
        for extra in ("A2", "A3", "A4"):   # ballast pins (high-Z, unused)
            if extra not in names:
                names.append(extra)
        import asyncio

        iface = await self._ensure_gpio(names)   # wait() ≈ 100 us: I2C pacing
        idx = {name: i for i, name in enumerate(names)}

        # Idle bus levels with both lines released (high-Z): HIGH on SDA/SCL
        # means the board's pull-ups are present and the bus is live; LOW or
        # unstable means open-drain bit-banging cannot work as-is.
        await iface.set_o(0)
        await iface.set_oe(0)
        await asyncio.sleep(0.1)   # let pull-ups settle
        idle_word = await iface.get_i()
        idle_levels = {name: bool((idle_word >> i) & 1)
                       for i, name in enumerate(names)}

        orientations = []
        for sda_name, scl_name in ((sda_pin.upper(), scl_pin.upper()),
                                   (scl_pin.upper(), sda_pin.upper())):
            bus = _I2C(iface, idx[sda_name], idx[scl_name])
            responders: list[int] = []
            for addr in range(0x08, 0x78):
                ok, _rx = await bus.xfer(addr)
                if ok:
                    responders.append(addr)

            ids: dict[str, dict] = {}
            for addr in responders:
                entry: dict = {"addr": hex(addr)}
                # 1) sequential read (no pointer): streams from current pointer
                ok, rx = await bus.xfer(addr, b"", 8)
                entry["seq_read"] = rx.hex() if ok else None
                # 2) random read, 1-byte pointer at 0x00 (sensors, AT24Cxx)
                ok, rx = await bus.xfer(addr, b"\x00", 8)
                entry["read_ptr_1B"] = rx.hex() if ok else None
                # 3) random read, 2-byte pointer at 0x0000 (FRAM/SRAM class)
                ok, rx = await bus.xfer(addr, b"\x00\x00", 8)
                entry["read_ptr_2B"] = rx.hex() if ok else None
                # 4) AT24Cxx device ID register at 0xAD (16-bit big-endian)
                ok, rx = await bus.xfer(addr, b"\xad", 2)
                entry["dev_id_0xAD"] = rx.hex() if ok else None
                ids[hex(addr)] = entry
            orientations.append({
                "sda": sda_name, "scl": scl_name,
                "responders": [hex(a) for a in responders],
                "ids": ids})
        return {"status": "ok", "idle_levels": idle_levels,
                "orientations": orientations}

    async def i2c_transfer(self, sda_pin: str, scl_pin: str, addr7_hex: str,
                           data_hex: str = "", read_len: int = 0) -> dict:
        """One targeted I2C transaction (bit-banged): optional write bytes
        then an optional read. `addr7_hex` is a 7-bit address like '50' or
        '0x50'; `data_hex` is hex byte groups ('aa bb cc', same convention as
        spi_transfer). Returns ACK + received bytes."""
        sda_name, scl_name = sda_pin.upper(), scl_pin.upper()
        if sda_name == scl_name:
            return {"status": "error",
                    "detail": "sda_pin and scl_pin must differ"}
        names = [p for p in (sda_name, scl_name) ]
        iface = await self._ensure_gpio(names)
        try:
            addr = int(addr7_hex, 16) & 0x7F
            groups = ([bytes.fromhex(g) for g in data_hex.split()]
                       if data_hex.strip() else [])
            write_data = b"".join(groups)
        except ValueError as e:
            return {"status": "error", "detail": f"bad hex: {e}"}
        bb = _I2C(iface, names.index(sda_name), names.index(scl_name))
        ok, rx = await bb.xfer(addr, write_data, read_len)
        return {"status": "ok", "addr7_hex": hex(addr), "ack": bool(ok),
                "tx_hex": write_data.hex(), "rx_hex": rx.hex()}

    async def _ensure_uart(self, rx_pin: str | None,
                           tx_pin: str | None, baud: int):
        """Load/switch the UART bitstream for (rx, tx); return (rx, tx, iface).

        A different pin pair costs a fresh bitstream flash; a changed baud on
        an already-loaded pair is just a register write."""
        from glasgow.abstract import GlasgowPin
        from glasgow.hardware.assembly import HardwareAssembly
        from glasgow.applet.interface.uart import UARTApplet

        rx = GlasgowPin.parse(rx_pin)[0] if rx_pin else None
        tx = GlasgowPin.parse(tx_pin)[0] if tx_pin else None
        key = (rx, tx)
        if self._uart_key != key:
            await self._stop_assembly()
            assembly = HardwareAssembly(device=self._device)
            applet = UARTApplet(assembly)
            args = types.SimpleNamespace(voltage={}, rx=rx, tx=tx,
                                         parity="none", stop_bits=1)
            applet.build(args)
            await assembly.start(self._device)
            await self._reassert_supply()
            setup_args = types.SimpleNamespace(baud=baud, auto_baud=True)
            await applet.setup(setup_args)
            self._assembly = assembly
            self._uart_key = key
            self._uart_iface = applet.uart_iface
            self._uart_applet = applet
        elif baud != getattr(self, "_uart_baud", None):
            setup_args = types.SimpleNamespace(baud=baud, auto_baud=True)
            await self._uart_applet.setup(setup_args)
        self._uart_baud = baud
        return rx, tx, self._uart_iface

    async def uart_capture(self, rx_pin: str = "A2", tx_pin: str | None = None,
                           seconds: float = 15.0, baud: int = 115200) -> dict:
        """Listen on a UART RX pin for up to `seconds`, capturing everything
        that arrives (auto-baud enabled — the stock applet locks onto the
        stream's bit time when it sees frame errors at the assumed rate).
        Optionally drive TX (`tx_pin`) so devices that handshake can talk.
        Returns captured bytes as hex + printable ASCII, detected baud,
        and RX error count."""
        import asyncio
        import time

        rx, tx, iface = await self._ensure_uart(rx_pin, tx_pin, baud)

        buf = bytearray()
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                chunk = await asyncio.wait_for(
                    iface.read_all(flush=False), timeout=min(remaining, 2.0))
                buf.extend(chunk)
            except (asyncio.TimeoutError, TimeoutError):
                pass   # quiet window; keep listening until the deadline
        detected_baud = await iface.get_baud()
        try:
            rx_errors = await iface._rx_errors
        except Exception:
            rx_errors = None
        printable = bytes(b if 32 <= b < 127 else 0x7f for b in buf).decode()
        return {"status": "ok", "rx_pin": str(rx), "tx_pin": str(tx) if tx else None,
                "seconds": seconds, "bytes_captured": len(buf),
                "hex": buf.hex(), "ascii": printable,
                "detected_baud": detected_baud, "rx_errors": rx_errors}

    async def uart_write(self, tx_pin: str, text: str,
                         rx_pin: str | None = None,
                         baud: int = 115200) -> dict:
        """Send `text` (UTF-8, exactly as given) out the TX pin.

        Pass `rx_pin` to also enable RX on that pin — then a later
        uart_capture with the same pair reuses this bitstream and an agent
        can drive a console loop: write -> capture -> write."""
        rx, tx, iface = await self._ensure_uart(rx_pin, tx_pin, baud)
        data = text.encode()
        await iface.write(data, flush=True)
        return {"status": "ok", "tx_pin": str(tx),
                "rx_pin": str(rx) if rx else None,
                "bytes_sent": len(data)}
