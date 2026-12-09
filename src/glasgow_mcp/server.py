"""glasgow-mcp: MCP server for safe LLM control of the Glasgow Embedded Explorer.

Tool surface (29 tools):
  session   device_list, device_open, device_close, device_info
  safety    e_stop, get_faults, clear_faults
  power     set_voltage, get_voltage, measure, mirror_voltage
  trip      set_trip_current, get_trip_current
  limits    set_voltage_limit, get_voltage_limit
  leds      led_test, led_blink
  SPI       spi_scan, spi_transfer, spi_transfer_gpio
  GPIO      gpio_selftest, gpio_blink, gpio_hold, gpio_write, gpio_read
  I2C       i2c_probe, i2c_transfer (open-drain bit-bang)
  UART      uart_capture (auto-baud), uart_send

Session/safety/power/LED tools use the direct device management API (no FPGA
bitstream); the applet-driven tools build and cache bitstreams on first use
per pin configuration (see src/glasgow_mcp/applets.py).

Transport: stdio. Config via --config or env GLASGOW_MCP_CONFIG -> JSON file with keys
{limits:{min_volts,max_volts,max_amps}, confirm_volts, confirm_amps,
 audit_path, state_path, auto_safe_on_fault}.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import replace

from mcp.server.fastmcp import FastMCP

from .safety import SafetyConfig
from .session import GlasgowSession


def _load_config(path: str | None = None) -> SafetyConfig:
    if path is None:
        path = os.environ.get("GLASGOW_MCP_CONFIG")
    if not path:
        return SafetyConfig()
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    limits = d.pop("limits", None)
    cfg = SafetyConfig(**d)
    if limits:
        cfg.limits = replace(cfg.limits, **limits)
    return cfg


_config = _load_config()
_session = GlasgowSession(_config)

mcp = FastMCP("glasgow")


def _need_guard() -> dict | None:
    """Structured error when no device is open (LLM-friendly, not an exception)."""
    if _session.guard is None:
        return {"status": "error", "detail": "no device open — call device_open first"}
    return None


def _port_spec(port: str) -> str:
    """Normalize 'all' to the device's full port spec; pass names through."""
    if port.strip().lower() in ("all",):
        return _session.device.all_ports
    return port


# -- session -----------------------------------------------------------------

@mcp.tool()
async def device_list() -> dict:
    """List connected Glasgows (USB serial numbers). Call before device_open.
    Note: uses a private enumeration API; call while no session is open."""
    from glasgow.hardware.device import GlasgowDevice
    from glasgow.support import usb
    try:
        ctx = usb.Context()
        devices = await GlasgowDevice._enumerate_devices(ctx)
    except Exception as e:
        return {"status": "error", "detail": str(e)}
    return {"status": "ok", "devices": sorted(devices.keys())}


@mcp.tool()
async def device_open(serial: str | None = None) -> dict:
    """Open the session (takes ownership of one Glasgow). Returns serial,
    revision, port map and capability flags. If multiple devices are
    connected, pass its USB serial number."""
    return await _session.open(serial=serial)


@mcp.tool()
async def device_close(safe_on_close: bool = True) -> dict:
    """Close the session. safe_on_close=true (default) runs the E-STOP
    sequence first so no supply stays live after the server exits."""
    return await _session.close(safe_on_close=safe_on_close)


@mcp.tool()
async def device_info() -> dict:
    """Device identity + active safety config. Call first in any session —
    it tells you which revision/ports exist and what the clamps are."""
    if _session.info is None:
        return {"status": "error", "detail": "no device open"}
    info = dict(_session.info)
    lim = _config.limits
    info["safety"] = {
        "limits": {"min_volts": lim.min_volts, "max_volts": lim.max_volts,
                   "max_amps": lim.max_amps},
        "confirm_volts": _config.confirm_volts,
        "confirm_amps": _config.confirm_amps,
        "auto_safe_on_fault": _config.auto_safe_on_fault,
    }
    return {"status": "ok", **info}


# -- safety --------------------------------------------------------------------

@mcp.tool()
async def e_stop() -> dict:
    """E-STOP: reset alerts, turn off ALL supplies, high-Z all pins, clear
    faults. Always allowed; mirrors the physical RESET button."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.safe()


@mcp.tool()
async def get_faults(port: str = "all") -> dict:
    """Read latched fault flags (overcurrent, over/under-voltage) for a port
    or all ports ('all'). Single port: {"port": "A", "faults": "none"|...};
    multi-port spec: {"ports": {"A": ..., "B": ...}} (the firmware answers
    one port at a time; this tool queries each in turn)."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.get_faults(_port_spec(port))


@mcp.tool()
async def clear_faults(port: str = "all") -> dict:
    """Clear latched fault flags (does NOT change supply state)."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.clear_faults(_port_spec(port))


# -- power -----------------------------------------------------------------------

@mcp.tool()
async def set_voltage(port: str, volts: float, confirm_risk: bool = False) -> dict:
    """Set the I/O supply voltage on a port (e.g. 'A', 'B' or 'AB'). 0.0 turns
    it off. Clamped to [min_volts, max_volts] from device_info; values above
    confirm_volts require confirm_risk=true. Returns measured-back state."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.set_voltage(port, volts, confirm_risk)


@mcp.tool()
async def get_voltage(port: str) -> dict:
    """Read the programmed supply voltage for a port."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.get_voltage(port)


@mcp.tool()
async def measure(port: str) -> dict:
    """Measure actual sense voltage (volts) and current (milliamps) on a port."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.measure(port)


@mcp.tool()
async def mirror_voltage(port: str, sense: str) -> dict:
    """Set `port` to the voltage sensed on `sense` (firmware clamps ±5%).
    Refused if the sensed value is outside the safety clamp."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.mirror_voltage(port, sense)


# -- trip current ------------------------------------------------------------------

@mcp.tool()
async def set_trip_current(port: str, amps: float, confirm_risk: bool = False) -> dict:
    """Set the overcurrent trip (amps). 0 disables protection — always requires
    confirm_risk=true. Values above confirm_amps require confirm_risk=true.
    Clamp max is the INA233 representable limit (~0.32767 A)."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.set_trip_current(port, amps, confirm_risk)


@mcp.tool()
async def get_trip_current(port: str) -> dict:
    """Read the programmed overcurrent trip (milliamps) for a port."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.get_trip_current(port)


# -- EEPROM voltage limit -----------------------------------------------------------

@mcp.tool()
async def set_voltage_limit(port: str, volts: float) -> dict:
    """Set the persistent per-port voltage limit (stored in device EEPROM;
    firmware rejects any supply request above it). 0-5 V."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.set_voltage_limit(port, volts)


@mcp.tool()
async def get_voltage_limit(port: str) -> dict:
    """Read the persistent per-port voltage limit (volts)."""
    err = _need_guard()
    if err:
        return err
    return await _session.guard.get_voltage_limit(port)


# -- status LEDs -----------------------------------------------------------------------

@mcp.tool()
async def led_test(on: bool = True) -> dict:
    """Latch the 4 firmware status LEDs (bits 0-3). on=false releases them.
    NOTE: while latched, firmware ERR/ACT indication is overridden — release
    with on=false when done."""
    err = _need_guard()
    if err:
        return err
    g = _session.guard
    state = 0b1111 if on else 0
    await g.device._test_leds(bool(on), state)
    r = {"status": "ok", "detail": "test LEDs latched" if on else "test LEDs released"}
    g.audit.record("led_test", {"on": bool(on)}, r)
    return r


@mcp.tool()
async def led_blink(times: int = 3, period_ms: int = 200) -> dict:
    """Blink the status LEDs `times` on/off cycles (T1 hardware demo).
    Releases the LEDs when finished."""
    err = _need_guard()
    if err:
        return err
    g = _session.guard
    n = max(1, min(times, 50))
    for _ in range(n):
        await g.device._test_leds(True, 0b1111)
        await asyncio.sleep(period_ms / 1000)
        await g.device._test_leds(False, 0)
        if n > 1:
            await asyncio.sleep(period_ms / 1000)
    r = {"status": "ok", "detail": f"blinked {n}x"}
    g.audit.record("led_blink", {"times": n, "period_ms": period_ms}, r)
    return r


# -- applet-driven interfaces ----------------------------------------------------

_runner = None  # lazy AppletRunner, bound to the currently open device


def _get_runner():
    """Return an AppletRunner for the open device (created on first use)."""
    global _runner
    if _session.device is None:
        return None
    if _runner is None or _runner.device is not _session.device:
        from .applets import AppletRunner
        _runner = AppletRunner(_session.device, state_path=_config.state_path)
    return _runner


@mcp.tool()
async def spi_transfer(cs: str, sck: str, mosi: str, miso: str,
                       data_hex: str, mode: int = 0, freq_khz: int = 100) -> dict:
    """Raw SPI exchange via FPGA applet. Pins named like 'A2' or 'B5'.
    data_hex: space-separated groups of hex bytes; each group is one
    CS-selected transaction (e.g. '03 000000' = read at address 0x000000 on a
    standard SPI SRAM). mode 0-3 per SPI spec (default 0), freq_khz default
    100. NOTE: the first call with a given pin map builds the bitstream and
    can take several minutes; later calls are instant."""
    err = _need_guard()
    if err:
        return err
    try:
        groups = [bytes.fromhex(g) for g in data_hex.split()]
    except ValueError as e:
        return {"status": "error", "detail": f"bad hex in data_hex: {e}"}
    if not groups or any(len(g) == 0 for g in groups):
        return {"status": "error", "detail": "data_hex must contain at least one byte group"}
    runner = _get_runner()
    try:
        rx_list = await runner.spi_transfer(cs, sck, mosi, miso, groups,
                                            mode=mode, freq_khz=freq_khz)
    except Exception as e:
        return {"status": "error", "detail": f"spi_transfer failed: {e}"}
    r = {"status": "ok",
         "transactions": [{"tx": tx.hex(), "rx": rx.hex()}
                          for tx, rx in zip(groups, rx_list)]}
    _session.guard.audit.record("spi_transfer",
        {"cs": cs, "sck": sck, "mosi": mosi, "miso": miso,
         "mode": mode, "freq_khz": freq_khz, "data_hex": data_hex}, r)
    return r


@mcp.tool()
async def spi_scan(pins: list[str], hint: dict | None = None) -> dict:
    """Brute-force SPI wiring discovery. Tries every assignment of the roles
    cs/sck/mosi/miso to distinct pins from `pins` (bit-banged over a raw-GPIO
    applet; one bitstream build, then all combos in seconds). A combo counts
    as alive when RDSR gets any response off constant-high MISO; live combos
    are verified with a write/read pattern at address 0. Returns the
    definitive match if found, else weak hits (and an exhaustive-fallback
    verdict of no sign of life). pins: e.g. ["A0","A1","A2","A4","A5"].
    hint (optional): {"sck":"A0",...} to test that mapping first."""
    err = _need_guard()
    if err:
        return err
    runner = _get_runner()
    try:
        r = await runner.spi_scan(pins, hint=hint)
    except Exception as e:
        return {"status": "error", "detail": f"spi_scan failed: {e}"}
    _session.guard.audit.record("spi_scan", {"pins": pins, "hint": hint}, r)
    return r


@mcp.tool()
async def spi_transfer_gpio(cs: str, sck: str, mosi: str, miso: str,
                            data_hex: str) -> dict:
    """spi_transfer over raw GPIO bit-banging (jtag_pinout bitstream; slower
    but independent of the hardware SPI applet). Same pin names and
    data_hex format as spi_transfer. Used to cross-check the spi_controller
    path pin by pin."""
    err = _need_guard()
    if err:
        return err
    try:
        groups = [bytes.fromhex(g) for g in data_hex.split()]
    except ValueError as e:
        return {"status": "error", "detail": f"bad hex in data_hex: {e}"}
    if not groups or any(len(g) == 0 for g in groups):
        return {"status": "error", "detail": "data_hex must contain at least one byte group"}
    runner = _get_runner()
    try:
        rx_list = await runner.spi_transfer_gpio(cs, sck, mosi, miso, groups)
    except Exception as e:
        return {"status": "error", "detail": f"spi_transfer_gpio failed: {e}"}
    r = {"status": "ok",
         "transactions": [{"tx": tx.hex(), "rx": rx.hex()}
                          for tx, rx in zip(groups, rx_list)]}
    _session.guard.audit.record("spi_transfer_gpio",
        {"cs": cs, "sck": sck, "mosi": mosi, "miso": miso,
         "data_hex": data_hex}, r)
    return r


@mcp.tool()
async def gpio_blink(pin: str = "A4", cycles: int = 5, period_ms: float = 500.0,
                     pins: list[str] | None = None) -> dict:
    """Blink a GPIO pin (HIGH half-period / LOW half-period x `cycles`),
    measuring port voltage + current at the midpoint of every phase — so an
    LED's polarity and load are visible electrically as well as visually.
    Leaves the pin high-Z when done. `pins`: full set of wired pins to include
    in the raw-GPIO bitstream (default A0..A4)."""
    err = _need_guard()
    if err:
        return err
    runner = _get_runner()
    try:
        r = await runner.gpio_blink(pin, cycles=cycles, period_ms=period_ms,
                                    pins=pins)
    except Exception as e:
        return {"status": "error", "detail": f"gpio_blink failed: {e}"}
    _session.guard.audit.record("gpio_blink",
                                {"pin": pin, "cycles": cycles,
                                 "period_ms": period_ms, "pins": pins}, r)
    return r


@mcp.tool()
async def gpio_hold(pin: str = "A4", level: bool = True, duration_s: float = 3.0,
                    interval_ms: float = 500.0, pins: list[str] | None = None) -> dict:
    """Drive a GPIO pin at one fixed level (true=HIGH, false=LOW) for
    `duration_s`, sampling port voltage + current every `interval_ms` —
    sustained-load measurement (e.g. LED current in one polarity). Leaves the
    pin high-Z when done."""
    err = _need_guard()
    if err:
        return err
    runner = _get_runner()
    try:
        r = await runner.gpio_hold(pin, level=level, duration_s=duration_s,
                                   interval_ms=interval_ms, pins=pins)
    except Exception as e:
        return {"status": "error", "detail": f"gpio_hold failed: {e}"}
    _session.guard.audit.record("gpio_hold",
                                {"pin": pin, "level": level,
                                 "duration_s": duration_s, "pins": pins}, r)
    return r


@mcp.tool()
async def i2c_probe(sda_pin: str = "A0", scl_pin: str = "A1") -> dict:
    """Blind I2C bus scan + ID readout. Tries both SDA/SCL orientations,
    scans all 112 valid 7-bit addresses (address+W only, like i2cdetect),
    then attempts generic ID reads on every responder: sequential read,
    random read with 1-byte and 2-byte pointers at 0, and the AT24Cxx
    device-ID register at 0xAD. Returns responders + raw read bytes per
    address; interpretation is left to the caller."""
    err = _need_guard()
    if err:
        return err
    runner = _get_runner()
    try:
        r = await runner.i2c_probe(sda_pin, scl_pin)
    except Exception as e:
        return {"status": "error", "detail": f"i2c_probe failed: {e}"}
    _session.guard.audit.record("i2c_probe",
                                {"sda": sda_pin, "scl": scl_pin}, r)
    return r


@mcp.tool()
async def uart_capture(rx_pin: str = "A2", tx_pin: str | None = None,
                       seconds: float = 15.0, baud: int = 115200) -> dict:
    """Listen on a UART RX pin for up to `seconds`, capturing everything that
    arrives (auto-baud enabled — the stock applet locks onto the stream's bit
    time when it sees frame errors at the assumed rate). Optionally drive TX
    (`tx_pin`) so devices that handshake can talk. Returns captured bytes as
    hex + printable ASCII, detected baud, and RX error count."""
    err = _need_guard()
    if err:
        return err
    runner = _get_runner()
    try:
        r = await runner.uart_capture(rx_pin, tx_pin=tx_pin,
                                      seconds=seconds, baud=baud)
    except Exception as e:
        return {"status": "error", "detail": f"uart_capture failed: {e}"}
    _session.guard.audit.record("uart_capture",
                                {"rx": rx_pin, "tx": tx_pin,
                                 "seconds": seconds, "baud": baud}, r)
    return r


@mcp.tool()
async def uart_send(tx_pin: str, text: str, rx_pin: str | None = None,
                    baud: int = 115200) -> dict:
    """Send a string (UTF-8, exactly as given — include \r\n if the remote
    side expects it) out the TX pin.

    Pass `rx_pin` to also enable RX on that pin; a later uart_capture with
    the same pair then reuses this bitstream. An agent can drive a console:
    uart_send -> uart_capture -> uart_send."""
    err = _need_guard()
    if err:
        return err
    runner = _get_runner()
    try:
        r = await runner.uart_write(tx_pin, text, rx_pin=rx_pin, baud=baud)
    except Exception as e:
        return {"status": "error", "detail": f"uart_send failed: {e}"}
    _session.guard.audit.record("uart_send",
                                {"tx": tx_pin, "rx": rx_pin}, r)
    return r


@mcp.tool()
async def gpio_write(pin: str, level: bool,
                     pins: list[str] | None = None) -> dict:
    """Drive a GPIO pin at one fixed level and leave it driven.

    The drive persists until e_stop / device_close (both high-Z all ports)
    or another gpio_* call. `pins` is the full wired set for this bitstream."""
    err = _need_guard()
    if err:
        return err
    runner = _get_runner()
    try:
        r = await runner.gpio_write(pin, level, pins=pins)
    except Exception as e:
        return {"status": "error", "detail": f"gpio_write failed: {e}"}
    _session.guard.audit.record("gpio_write",
                                {"pin": pin, "level": level}, r)
    return r


@mcp.tool()
async def gpio_read(pins: list[str]) -> dict:
    """Read the current logic level of each listed pin (input path).

    `pins` is the full wired set for this bitstream; levels are reported per
    pin. A driven pin reads back its own drive state."""
    err = _need_guard()
    if err:
        return err
    runner = _get_runner()
    try:
        r = await runner.gpio_read(pins)
    except Exception as e:
        return {"status": "error", "detail": f"gpio_read failed: {e}"}
    _session.guard.audit.record("gpio_read", {"pins": pins}, r)
    return r


@mcp.tool()
async def i2c_transfer(sda_pin: str, scl_pin: str, addr7_hex: str,
                       data_hex: str = "", read_len: int = 0) -> dict:
    """One targeted I2C transaction (bit-banged): optional write bytes then
    an optional read. `addr7_hex` is a 7-bit address like '50' or '0x50';
    `data_hex` is hex byte groups ('aa bb cc'). Returns ACK + received
    bytes — use after i2c_probe has identified the device."""
    err = _need_guard()
    if err:
        return err
    runner = _get_runner()
    try:
        r = await runner.i2c_transfer(sda_pin, scl_pin,
                                      addr7_hex, data_hex=data_hex,
                                      read_len=read_len)
    except Exception as e:
        return {"status": "error", "detail": f"i2c_transfer failed: {e}"}
    _session.guard.audit.record("i2c_transfer",
                                {"sda": sda_pin, "scl": scl_pin,
                                 "addr7_hex": addr7_hex}, r)
    return r


@mcp.tool()
async def gpio_selftest(pins: list[str]) -> dict:
    """Drive each pin high then low and read it back through the FPGA input
    path; verifies raw GPIO output-enable/input plumbing per pin. Use to
    validate that scan results are trustworthy."""
    err = _need_guard()
    if err:
        return err
    runner = _get_runner()
    try:
        r = await runner.gpio_selftest(pins)
    except Exception as e:
        return {"status": "error", "detail": f"gpio_selftest failed: {e}"}
    _session.guard.audit.record("gpio_selftest", {"pins": pins}, r)
    return r


def main() -> None:
    """Entry point: run the MCP server over stdio.

    Config file via --config (or the GLASGOW_MCP_CONFIG env var)."""
    global _config, _session
    parser = argparse.ArgumentParser(
        prog="glasgow-mcp",
        description="MCP server for safe LLM control of the Glasgow "
                    "Embedded Explorer (stdio transport).")
    parser.add_argument("--config", metavar="PATH", default=None,
                        help="JSON config file (limits, confirm thresholds, "
                             "audit path); defaults to $GLASGOW_MCP_CONFIG, "
                             "then built-in defaults")
    args = parser.parse_args()
    if args.config:
        _config = _load_config(args.config)
        _session = GlasgowSession(_config)
    mcp.run(transport="stdio")
