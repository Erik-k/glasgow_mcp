---
name: glasgow-mcp
description: Control the Glasgow Embedded Explorer (power supplies, GPIO, SPI, I2C, bidirectional UART) via MCP tools with layered safety. Use when a task involves powering or probing electronics through the Glasgow device.
---

# Glasgow MCP — usage guide for agents

MCP server exposing the Glasgow Embedded Explorer's full instrument surface:
session/safety/power/LED control plus applet-driven SPI, raw GPIO, bit-banged I²C
and bidirectional UART (auto-baud). 29 tools in total.

## When to use
- A task needs physical I/O through the Glasgow: powering a device under test (DUT),
  verifying supply voltages/currents with the device's own INA233 sense, blinking status
  LEDs, SPI/I²C probing or transactions, GPIO drive/read, UART console work.

## Setup
- The MCP server runs on the machine the Glasgow is physically plugged into and speaks
  MCP over stdio (`python3 -m glasgow_mcp.server --config config/default.json`).
- Config (`config/default.json`): voltage/current clamps (defaults 1.8–5 V,
  ≤0.32767 A), risk-confirmation thresholds, audit log path, auto-safe-on-fault.

## Tool reference (29 tools)
| Group | Tools |
|---|---|
| session | `device_list`, `device_open(serial?)`, `device_close(safe_on_close=true)`, `device_info` (**call first**) |
| safety | `e_stop`, `get_faults(port="all")` (single port → `faults`; multi-port/all → per-port `ports` dict), `clear_faults(port="all")` |
| power | `set_voltage(port, volts, confirm_risk?)`, `get_voltage(port)`, `measure(port)` (V + mA), `mirror_voltage(port, sense)` |
| trip current | `set_trip_current(port, amps, confirm_risk?)`, `get_trip_current(port)` |
| EEPROM limit | `set_voltage_limit(port, volts)`, `get_voltage_limit(port)` |
| status LEDs | `led_test(on=true)`, `led_blink(times=3, period_ms=200)` |
| SPI | `spi_scan(cs,sck,mosi,miso,freq_khz?)` (blind scan), `spi_transfer(...)` (hardware applet; each space-separated hex group = one CS transaction), `spi_transfer_gpio(...)` (bit-banged fallback) |
| GPIO | `gpio_selftest(pins)` (verify OE/input path), `gpio_blink(pin, cycles, period_ms, pins?)`, `gpio_hold(pin, level, duration_s, interval_ms, pins?)` (both leave pin high-Z), `gpio_write(pin, level, pins?)` (**leaves pin driven** until e_stop/close/next gpio_* call), `gpio_read(pins)` |
| I2C | `i2c_probe(sda_pin, scl_pin)` (blind scan + ID reads, both orientations), `i2c_transfer(sda,scl,addr7_hex,data_hex?,read_len?)` (one targeted transaction: optional write bytes then optional read) |
| UART | `uart_capture(rx_pin, tx_pin?, seconds=15, baud=115200)` (auto-baud; hex+ascii+detected baud+rx_errors), `uart_send(tx_pin, text, rx_pin?, baud=115200)` (UTF-8 exactly as given — include `\r\n` if the remote side expects it) |

Notes for agents:
- `pins` on GPIO tools is the **full wired set** for that bitstream; a different pin
  list costs one FPGA re-flash (~2 s, cached by design).
- UART: pass both rx and tx with the same pair to send *and* capture without
  re-flashing. Auto-baud locks onto whatever stream arrives.

## Safety model (defense in depth)
- **Firmware is the authoritative backstop**: hardware overcurrent trip,
  voltage-window alerts, EEPROM per-port limit that rejects higher requests.
- **L1 clamps** — server rejects out-of-range before device contact
  (defaults: 1.8–5 V, ≤0.32767 A; revC documented standard).
- **L2 policy gates** — `status:"risk"` results mean the op was NOT executed;
  re-call with `confirm_risk=true` only if the task genuinely requires it.
- **L3 audit** — every power-state change + fault → JSONL at `audit_path`.
- **L4 auto e-stop** — any latched fault after an op triggers the safe()
  sequence automatically; result comes back as `status:"fault"`.
- Every power tool returns measured-back state (sense-and-verify).

## FX2 wedge + recovery (known issue)
Occasionally a bitstream download wedges the on-board FX2: subsequent calls
fail with `LIBUSB_ERROR_OTHER [-99]` / `LIBUSB_TRANSFER_ERROR`, and even
`device_close` may report an error. The device is dead until a USB soft-reset
of its bus id (find it with `lsusb | grep 20b7`):

```bash
echo <busid> > /sys/bus/usb/drivers/usb/unbind && sleep 2 \
  && echo <busid> > /sys/bus/usb/drivers/usb/bind
```

No replug, no reboot needed — the next MCP session works normally. `device_close` is
tolerant: it always cleans up session state and returns a structured error.

## Troubleshooting
- `status:"error"` with "no device open" → call `device_open` first.
- `LIBUSB_ERROR_OTHER [-99]` anywhere → FX2 wedge; run the recovery recipe above.
- revC3 profile: ports A/B only, current sense present, 1.8–5 V standard.

## Verification (headless, no hardware needed)
```bash
python3 -m pytest tests/ -q          # unit + lifecycle dry-run
python3 tests/mcp_smoke.py           # real stdio MCP handshake vs subprocess (29-tool surface check)
```
