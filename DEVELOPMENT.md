# Thermal Printer (MXW01 / C15) - Technical & LLM Developer Guide

This document provides system-level architecture specifications, BLE protocol reverse-engineering details, and development guidelines for the `thermal-printer` microservice and web studio. It is optimized for Large Language Models (LLMs) and developers maintaining or extending this codebase.

---

## 1. System Architecture

```
+-------------------------------------------------------------------------------+
|                       Clients & Integrations                                  |
|   - Web Studio (web/index.html)        - Home Assistant (MQTT Discovery)      |
|   - REST API Consumers (/print/json)   - CLI Tools (src/btprinter/cli.py)     |
+-------------------------------------------------------------------------------+
                                        |
                                        v
+-------------------------------------------------------------------------------+
|                       FastAPI Bridge (bridge.py : 8058)                       |
|   - Endpoints: /status, /preview/json, /print/json, /print                    |
|   - MQTT Client (paho-mqtt) with automatic HA entities registration           |
|   - Asynchronous BLE Keepalive Task (periodic 60s ping to prevent sleep)      |
+-------------------------------------------------------------------------------+
                                        |
                                        v
+-------------------------------------------------------------------------------+
|                       btprinter Rendering Engine (src/)                       |
|   - markdown.py: Markdown parser with checklist [-] and block builder         |
|   - render.py: Text layout, line wrapping, font rendering (DejaVu + Symbola)  |
|   - dither.py: 10 Dithering algorithms (Atkinson, Stucki, Floyd-Steinberg...)  |
|   - gray.py / calibrate.py: Gamma correction and contrast curves              |
+-------------------------------------------------------------------------------+
                                        |
                                        v
+-------------------------------------------------------------------------------+
|                   BLE Protocol & Hardware Layer (Bleak)                       |
|   - mxw01.py / protocol.py: Packet framing (0x22 0x21), CRC/checksums, chunks |
|   - Gatt Characteristic Write (0xAE01 Control, 0xAE03 Data Chunks)            |
|   - Gatt Characteristic Notify (0xAE02 Telemetry & ACKs)                      |
+-------------------------------------------------------------------------------+
```

---

## 2. Hardware Specifications & BLE Protocol (MXW01 / C15)

The target hardware is the standard 58mm portable "cat" thermal printer (MXW01, C15, Fun Print, TinyPrint):

- **Resolution**: 203 DPI (8 dots/mm)
- **Print Width**: 384 dots per line (48 mm printable on 58 mm roll)
- **Frame Header**: `0x22 0x21`
- **GATT Service UUID**: `0000ae30-0000-1000-8000-00805f9b34fb`
  - **Control Characteristic** (`0000ae01-...`): Write without response (commands)
  - **Notify Characteristic** (`0000ae02-...`): Notifications / telemetry responses
  - **Data Characteristic** (`0000ae03-...`): Chunked raster image data (48 bytes per dot-line)

### Command OpCodes
| OpCode | Purpose | Notes |
| :--- | :--- | :--- |
| `0xA1` | Query Status | Returns flags (paper out, door open, low batt), battery %, head temp °C |
| `0xA2` | Set Intensity | Thermal head heat duration (default `0x5D` = 93) |
| `0xA9` | Request Print | Specifies number of raster dot-lines to print |
| `0xAD` | Flush Buffer | Clears internal print queue |
| `0xAA` | Print Complete | Firmware notification sent when execution finishes |

---

## 3. Keepalive & Sleep Prevention Mechanism

- **The Problem**: The printer's onboard firmware enters deep sleep and turns off Bluetooth after ~3 minutes of inactivity.
- **The Solution**: An asyncio background loop (`keepalive_loop()` in `bridge.py`) sends a status query (`0xA1`) or ping every 60 seconds.
- **Auto-Reconnection**: If disconnected, `disconnected_callback` flags the state and initiates exponential backoff reconnects to preserve connection reliability.

---

## 4. Rendering Pipeline & Unicode Fallback

1. **Input Types**: Text, Markdown, Image URL, Raw Image, or File Upload.
2. **Text & Markdown Rendering**:
   - Primary font: `DejaVuSans.ttf` / `DejaVuSansMono.ttf`.
   - **Emoji & Symbol Fallback**: If a glyph is missing in DejaVu, `render.py` transparently falls back to `Symbola.ttf` to prevent missing glyph rectangles (tofu `□`).
3. **Image Dithering**:
   - Converts RGB/RGBA to 1-bit monochrome bitmap of exact width 384px.
   - Algorithms implemented in `dither.py`: Stucki, Atkinson, Floyd-Steinberg, Jarvis, Burkes, Sierra, Bayer matrix, Blue Noise, and Halftone.

---

## 5. Docker Deployment & Host DBus Requirements

Because Bleak communicates directly with the Linux Bluetooth daemon (`bluetoothd` via BlueZ DBus), the container requires:
- `network_mode: host`
- `privileged: true`
- Volume mount: `/var/run/dbus:/var/run/dbus`

### BlueZ LE bearer (MXW01)

The MXW01 advertisement sets the "Simultaneous LE and BR/EDR" flag even though the printer has no usable classic Bluetooth. BlueZ then attempts a BR/EDR page and fails with `Page Timeout`. On Linux the driver tries to set `org.bluez.Device1.PreferredBearer = "le"` before connecting. That property is experimental, so the host should have:

```ini
[General]
Experimental = true
```

in `/etc/bluetooth/main.conf`, followed by `sudo systemctl restart bluetooth`. If the property is unavailable the driver still attempts the normal connection, so existing working setups are not broken; a final connection failure adds a hint about enabling experimental mode.

---

## 6. Developer & LLM Guidelines

1. **Non-blocking Event Loop**: Always use asynchronous Bleak methods (`await client.write_gatt_char(...)`). Never block the FastAPI asyncio loop with CPU-heavy loops or synchronous network calls.
2. **Chunk Size Integrity**: raster writes must stay within the characteristic's `max_write_without_response_size` and never exceed the protocol's 48-byte maximum. `print_lines()` computes the chunk size at runtime; do not hard-code 48.
3. **Preserve Font Assets**: Never delete or move `fonts/Symbola.ttf` without updating fallback logic in `src/btprinter/render.py`.
