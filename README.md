# glasgow-mcp

An MCP (Model Context Protocol) server for the [Glasgow Embedded Explorer](https://glasgow-embedded.org/) —
the "Scots Army Knife" for electronics. It exposes the device's power supplies, GPIO,
SPI, I²C and UART capabilities as MCP tools with a layered safety model, so an LLM agent
can drive real hardware through well-defined, audited operations instead of raw CLI calls.

## Features

- **Session & device management** — list, open and close Glasgow devices; read device info.
- **Controlled power delivery** — set/get port voltages and trip currents within configured
  limits, measure back voltage/current via the on-board INA233 sense, mirror a reference
  voltage to another port.
- **Safety layers (defense in depth)** — server-side clamps, risk-confirmation gates,
  JSONL audit log of every power-state change and fault, and automatic e-stop when a
  latched hardware fault is detected after an operation. The Glasgow's own firmware
  (overcurrent trip, voltage-window alerts, EEPROM per-port limits) remains the
  authoritative backstop.
- **Applet-driven instrumentation** — SPI scan/transfer (hardware applet plus a bit-banged
  GPIO fallback), blind I²C probing and targeted transactions, raw GPIO drive/read/blink/hold,
  bidirectional UART with auto-baud capture.
- **Status LEDs** — test and blink patterns for visual confirmation.

## Requirements

- Python 3.13+
- A Glasgow Embedded Explorer (revC documented standard: ports A/B, current sense, 1.8–5 V)
- The upstream [`glasgow`](https://github.com/glasgowembedded/glasgow) Python package and
  its toolchain installed on the machine the device is plugged into
- The official MCP Python SDK

> **This project is not a replacement for the Glasgow toolchain.** It drives the
> device through the upstream `glasgow` Python package, so you must already have a
> working Glasgow installation (including its bitstream toolchain — yosys/nextpnr
> for FPGA applets) on the machine running this server. Verify the toolchain works
> (e.g. `glasgow list` succeeds) before using glasgow-mcp.

> **Version match matters.** glasgow-mcp is developed and tested against the
> upstream Glasgow **git** repository (the device firmware and host software speak
> a versioned management protocol; e.g. this project targets API level 9). The
> PyPI `glasgow` release can lag behind current device firmware — and an older
> host package will try to **auto-reflash your device with its bundled firmware**
> on version mismatch. That is harmless in normal use but disruptive over
> usbipd/WSL passthrough (the device re-enumerates mid-session and the USB
> attachment is lost). If `glasgow list` warns about an API-level mismatch,
> update your `glasgow` install from the upstream git repo before using
> glasgow-mcp.

## Installation

```bash
git clone <this repo>
cd glasgow-mcp
python3 -m venv .venv && . .venv/bin/activate
pip install -e .
```

## Configuration

`config/default.json`:

```json
{
  "limits": {"min_volts": 1.8, "max_volts": 5.0, "max_amps": 0.32767},
  "confirm_volts": 3.3,
  "confirm_amps": 0.1,
  "audit_path": "audit.jsonl",
  "auto_safe_on_fault": true
}
```

- `limits` — hard clamps enforced by the server before any device contact.
- `confirm_volts` / `confirm_amps` — thresholds above which an operation returns
  `status:"risk"` and is **not** executed unless re-called with `confirm_risk=true`.
- `audit_path` — JSONL audit trail of power-state changes and faults.
- `auto_safe_on_fault` — run the device safe sequence automatically on a latched fault.

## Running

The server speaks MCP over stdio:

```bash
python3 -m glasgow_mcp.server --config config/default.json
```

Register it with any MCP client (for example, as a server named `glasgow`). The Glasgow
must be reachable via USB from the machine running the server; on Linux this typically
requires udev rules or `--privileged` container access for libusb.

## Tool surface

| Group | Tools |
|---|---|
| session | `device_list`, `device_open(serial?)`, `device_close(safe_on_close=true)`, `device_info` |
| safety | `e_stop`, `get_faults(port)`, `clear_faults(port)` |
| power | `set_voltage(port, volts, confirm_risk?)`, `get_voltage(port)`, `measure(port)`, `mirror_voltage(port, sense)` |
| trip current | `set_trip_current(port, amps, confirm_risk?)`, `get_trip_current(port)` |
| EEPROM limit | `set_voltage_limit(port, volts)`, `get_voltage_limit(port)` |
| status LEDs | `led_test(on)`, `led_blink(times, period_ms)` |
| SPI | `spi_scan(...)`, `spi_transfer(...)`, `spi_transfer_gpio(...)` |
| GPIO | `gpio_selftest(pins)`, `gpio_blink(pin, ...)`, `gpio_hold(pin, level, ...)`, `gpio_write(pin, level)`, `gpio_read(pins)` |
| I²C | `i2c_probe(sda_pin, scl_pin)`, `i2c_transfer(sda, scl, addr7_hex, data_hex?, read_len?)` |
| UART | `uart_capture(rx_pin, tx_pin?, seconds, baud)`, `uart_send(tx_pin, text, rx_pin?, baud)` |

See [SKILL.md](SKILL.md) for the full agent-facing usage guide, including pin semantics,
the safety model in detail, and troubleshooting.

## Testing

```bash
python3 -m pytest tests/ -q     # unit + lifecycle tests (no hardware needed)
python3 tests/mcp_smoke.py      # stdio MCP handshake smoke test against a subprocess
```

The test suite uses a fake device layer, so it runs headless without a Glasgow attached.

## Notes on GPIO tools

- `pins` is the full wired pin set for the currently loaded bitstream; using a different
  pin list triggers one FPGA re-flash (a couple of seconds, cached by design).
- `gpio_blink` and `gpio_hold` leave the pin high-impedance when done; `gpio_write`
  leaves the pin driven until `e_stop`, device close, or the next `gpio_*` call.
- UART capture auto-bauds onto whatever stream arrives; pass both rx and tx pins to send
  and capture without re-flashing.

## Known issue: FX2 wedge after bitstream download

Occasionally a bitstream download wedges the on-board FX2 USB controller: subsequent calls
fail with `LIBUSB_ERROR_OTHER [-99]` / `LIBUSB_TRANSFER_ERROR`. Recovery is a USB soft-reset
of the device node (no replug or reboot needed):

```bash
# find the bus id with: lsusb | grep 20b7
echo <busid> > /sys/bus/usb/drivers/usb/unbind && sleep 2 \
  && echo <busid> > /sys/bus/usb/drivers/usb/bind
```

## License

This project is dual-licensed as **0BSD OR Apache-2.0**, the same terms as the upstream
Glasgow project (see `LICENSE-0BSD.txt` and `LICENSE-Apache-2.0.txt`).

## Acknowledgements

This project would not exist without the [Glasgow Embedded Explorer](https://glasgow-embedded.org/)
and its open-source toolchain by the Glasgow project authors.
