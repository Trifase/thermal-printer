import asyncio
import base64
from datetime import datetime
import io
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Optional
import uuid

from fastapi import Body, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from paho.mqtt import client as mqtt_client
from PIL import Image, ImageFile
ImageFile.LOAD_TRUNCATED_IMAGES = True
import uvicorn

from btprinter import dither, markdown, render
from btprinter.markdown import markdown_blocks
from btprinter.mxw01 import MXW01Printer, PrinterStatus

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("thermal-bridge")

PRINTER_MAC = os.getenv("PRINTER_MAC", "48:0F:57:52:D1:A8")
MQTT_HOST = os.getenv("MQTT_HOST", "127.0.0.1")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_TOPIC_PREFIX = os.getenv("MQTT_TOPIC_PREFIX", "printer")
HA_DISCOVERY = os.getenv("HA_DISCOVERY", "true").lower() in ("true", "1", "yes")
HTTP_PORT = int(os.getenv("HTTP_PORT", "8058"))
INTENSITY = int(os.getenv("INTENSITY", "93"))  # 0x5D
KEEPALIVE_INTERVAL = int(os.getenv("KEEPALIVE_INTERVAL", "60"))
LOG_DIR = os.getenv("LOG_DIR", os.path.join(os.path.dirname(__file__), "logs"))
PRINT_LOG_FILE = os.getenv("PRINT_LOG_FILE", os.path.join(LOG_DIR, "print_history.jsonl"))
IMAGES_LOG_DIR = os.path.join(LOG_DIR, "images")
_log_lock = threading.Lock()

printer = MXW01Printer(address=PRINTER_MAC, intensity=INTENSITY)
mqtt = None
keepalive_task = None
app = FastAPI(title="Thermal Printer Bridge (MXW01)", version="1.2.0")


def get_mqtt_client():
    client = mqtt_client.Client(
        mqtt_client.CallbackAPIVersion.VERSION2,
        client_id="thermal-printer-bridge",
    )
    return client


def publish_ha_discovery(client):
    if not HA_DISCOVERY:
        return

    device_info = {
        "identifiers": [f"thermal_printer_{PRINTER_MAC.replace(':', '')}"],
        "name": "Cat Printer MXW01",
        "model": "MXW01 (C15 58mm)",
        "manufacturer": "TinyPrint / FunPrint",
    }

    avail_topic = f"{MQTT_TOPIC_PREFIX}/status"

    # Clear obsolete binary sensors
    client.publish("homeassistant/binary_sensor/thermal_printer/paper/config", "", retain=True)
    client.publish("homeassistant/binary_sensor/thermal_printer/cover/config", "", retain=True)

    # Battery Level Sensor (%)
    bat_config = {
        "name": "Printer Battery",
        "unique_id": f"printer_{PRINTER_MAC.replace(':', '')}_battery",
        "device_class": "battery",
        "state_class": "measurement",
        "unit_of_measurement": "%",
        "state_topic": f"{MQTT_TOPIC_PREFIX}/attributes",
        "value_template": "{{ value_json.battery_level }}",
        "availability_topic": avail_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device_info,
    }
    client.publish(
        "homeassistant/sensor/thermal_printer/battery/config",
        json.dumps(bat_config),
        retain=True,
    )

    # Head Temperature Sensor (°C)
    temp_config = {
        "name": "Printer Temperature",
        "unique_id": f"printer_{PRINTER_MAC.replace(':', '')}_temperature",
        "device_class": "temperature",
        "state_class": "measurement",
        "unit_of_measurement": "°C",
        "state_topic": f"{MQTT_TOPIC_PREFIX}/attributes",
        "value_template": "{{ value_json.temperature }}",
        "availability_topic": avail_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device_info,
    }
    client.publish(
        "homeassistant/sensor/thermal_printer/temperature/config",
        json.dumps(temp_config),
        retain=True,
    )

    # Battery Low Binary Sensor
    bat_low_config = {
        "name": "Printer Battery Low",
        "unique_id": f"printer_{PRINTER_MAC.replace(':', '')}_battery_low",
        "device_class": "battery",
        "state_topic": f"{MQTT_TOPIC_PREFIX}/attributes",
        "value_template": "{{ 'ON' if value_json.battery_low else 'OFF' }}",
        "availability_topic": avail_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device_info,
    }
    client.publish(
        "homeassistant/binary_sensor/thermal_printer/battery_low/config",
        json.dumps(bat_low_config),
        retain=True,
    )
    log.info("Home Assistant MQTT Discovery published")


def render_payload_to_image(data: dict) -> tuple[Image.Image, int]:
    """Render a job payload into a 1-bit PIL Image (384px wide) and return (image, content_height)."""
    job_type = data.get("type", "markdown")
    content = data.get("content", "")
    size = int(data.get("size", 20))
    align = data.get("align", "left")
    feed_lines = int(data.get("feed", 40))
    bold = bool(data.get("bold", False))
    mono = bool(data.get("mono", False))
    font = data.get("font", None)
    dither_method = data.get("dither", "stucki")
    gamma = float(data.get("gamma", 1.3))
    sharpen = float(data.get("sharpen", 100.0))
    rotate = bool(data.get("rotate", True))

    if job_type == "markdown":
        blocks = markdown_blocks(content, size=size, align=align)
        img = render.threshold(render.render_image(blocks))
    elif job_type == "text":
        blocks = render.text_blocks(content, font_path=font, size=size, align=align, bold=bold, mono=mono)
        img = render.threshold(render.render_image(blocks))
    elif job_type == "image":
        if "," in content:
            content = content.split(",", 1)[1]
        img_bytes = base64.b64decode(content)
        raw_img = Image.open(io.BytesIO(img_bytes))
        img = dither.dither_image(raw_img, rotate=rotate, gamma=gamma, sharpen=sharpen, method=dither_method)
    else:
        raise ValueError(f"Unknown job type: {job_type}")

    content_height = img.height
    if feed_lines > 0:
        canvas = Image.new("1", (img.width, img.height + feed_lines), 1)
        canvas.paste(img, (0, 0))
        img = canvas

    return img, content_height


def get_client_info(request: Request) -> dict:
    """Extract client origin IP, proxy metadata, endpoint and user agent."""
    forwarded_for = request.headers.get("x-forwarded-for")
    real_ip = request.headers.get("x-real-ip")
    cf_ip = request.headers.get("cf-connecting-ip")

    if cf_ip:
        source_ip = cf_ip.strip()
    elif forwarded_for:
        source_ip = forwarded_for.split(",")[0].strip()
    elif real_ip:
        source_ip = real_ip.strip()
    elif request.client:
        source_ip = request.client.host
    else:
        source_ip = "unknown"

    info = {
        "source": "http",
        "endpoint": f"{request.method} {request.url.path}",
        "source_ip": source_ip,
    }
    if request.client and request.client.host != source_ip:
        info["proxy_ip"] = request.client.host
    if forwarded_for:
        info["forwarded_for"] = forwarded_for
    if request.headers.get("user-agent"):
        info["user_agent"] = request.headers.get("user-agent")
    if request.headers.get("origin"):
        info["origin"] = request.headers.get("origin")
    elif request.headers.get("referer"):
        info["referer"] = request.headers.get("referer")
    return info


def save_print_image(job_id: str, ts_prefix: str, content: str) -> tuple[Optional[str], Optional[dict]]:
    """Decode base64 image payload, persist original file in logs/images/, and return reference + metadata."""
    try:
        header = ""
        b64_data = content
        if "," in content:
            header, b64_data = content.split(",", 1)

        img_bytes = base64.b64decode(b64_data)
        ext = "png"
        meta = {"bytes": len(img_bytes)}

        try:
            with Image.open(io.BytesIO(img_bytes)) as raw_img:
                fmt = (raw_img.format or "").upper()
                meta["width"] = raw_img.width
                meta["height"] = raw_img.height
                if fmt:
                    meta["format"] = fmt
                    ext = "jpg" if fmt == "JPEG" else fmt.lower()
        except Exception:
            m = re.search(r"image/([a-zA-Z0-9+.-]+)", header)
            if m:
                raw_ext = m.group(1).lower()
                ext = "jpg" if raw_ext == "jpeg" else raw_ext

        os.makedirs(IMAGES_LOG_DIR, exist_ok=True)
        filename = f"{ts_prefix}_{job_id}.{ext}"
        filepath = os.path.join(IMAGES_LOG_DIR, filename)
        with open(filepath, "wb") as f:
            f.write(img_bytes)

        return f"images/{filename}", meta
    except Exception as e:
        log.warning("Failed to save image copy for print log: %s", e)
        return None, {"save_error": str(e)}


def write_print_log(entry: dict) -> None:
    """Append a structured JSON line to print_history.jsonl safely."""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False)
        with _log_lock:
            with open(PRINT_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception as e:
        log.error("Failed to write print log entry: %s", e)


async def handle_print_job(job_type: str, content: str, options: dict = None, source_info: dict = None):
    options = options or {}
    started_at = time.monotonic()
    now = datetime.now().astimezone()
    job_id = uuid.uuid4().hex[:8]
    ts_prefix = now.strftime("%Y%m%d_%H%M%S")

    clean_options = {k: v for k, v in options.items() if k not in ("content", "type")}
    image_ref = None
    image_meta = None
    if job_type == "image":
        image_ref, image_meta = save_print_image(job_id, ts_prefix, content)

    status = "error"
    rendered_lines = None
    height_mm = None
    error_msg = None

    try:
        data = {**options, "type": job_type, "content": content}
        img, _ = render_payload_to_image(data)
        lines = render.pack_image(img)
        rendered_lines = len(lines)
        height_mm = round(rendered_lines / 8.0, 1)
        log.info("Processing print job [%s]: type=%s, lines=%d", job_id, job_type, rendered_lines)
        await printer.print_lines(lines, feed_lines=0)
        status = "success"
        return True
    except Exception as e:
        error_msg = str(e)
        log.exception("Print job [%s] failed: %s", job_id, e)
        await printer.disconnect()
        raise
    finally:
        entry = {
            "id": job_id,
            "timestamp": now.isoformat(timespec="seconds"),
            **(source_info or {"source": "internal"}),
            "type": job_type,
            "status": status,
            "duration_ms": round((time.monotonic() - started_at) * 1000),
        }
        if rendered_lines is not None:
            entry["rendered_lines"] = rendered_lines
            entry["height_mm"] = height_mm
        if job_type == "image":
            entry["image_ref"] = image_ref
            if image_meta:
                entry["image_meta"] = image_meta
        else:
            entry["content"] = content
        if clean_options:
            entry["options"] = clean_options
        if error_msg:
            entry["error"] = error_msg
        write_print_log(entry)


def on_mqtt_connect(client, userdata, flags, rc, properties=None):
    log.info("Connected to MQTT broker (rc=%s)", rc)
    client.publish(f"{MQTT_TOPIC_PREFIX}/status", "online", retain=True)
    publish_ha_discovery(client)

    topics = [
        f"{MQTT_TOPIC_PREFIX}/print/markdown",
        f"{MQTT_TOPIC_PREFIX}/print/text",
        f"{MQTT_TOPIC_PREFIX}/print/image",
        f"{MQTT_TOPIC_PREFIX}/print/json",
    ]
    for t in topics:
        client.subscribe(t)
        log.info("Subscribed to %s", t)


def on_mqtt_message(client, userdata, msg):
    topic = msg.topic
    payload_str = msg.payload.decode("utf-8", errors="ignore")
    log.info("MQTT msg received on %s (%d bytes)", topic, len(payload_str))

    loop = userdata.get("loop")
    if not loop:
        return

    mqtt_source = {"source": "mqtt", "topic": topic}
    if topic.endswith("/markdown"):
        asyncio.run_coroutine_threadsafe(handle_print_job("markdown", payload_str, source_info=mqtt_source), loop)
    elif topic.endswith("/text"):
        asyncio.run_coroutine_threadsafe(handle_print_job("text", payload_str, source_info=mqtt_source), loop)
    elif topic.endswith("/image"):
        asyncio.run_coroutine_threadsafe(handle_print_job("image", payload_str, source_info=mqtt_source), loop)
    elif topic.endswith("/json"):
        try:
            data = json.loads(payload_str)
            job_type = data.get("type", "text")
            content = data.get("content", "")
            asyncio.run_coroutine_threadsafe(handle_print_job(job_type, content, data, source_info=mqtt_source), loop)
        except Exception as e:
            log.error("Failed to parse JSON print job: %s", e)


@app.get("/", response_class=HTMLResponse)
async def get_index():
    candidates = [
        os.path.join(os.path.dirname(__file__), "web", "index.html"),
        os.path.join(os.path.dirname(__file__), "static", "index.html"),
        "web/index.html",
        "index.html",
    ]
    for p in candidates:
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read()
    return "<h1>MXW01 Thermal Printer Bridge</h1><p>Web UI file not found.</p>"


@app.get("/health")
async def health():
    return {"status": "ok", "mac": PRINTER_MAC, "device": "MXW01"}


def get_bluetooth_info(mac: str = PRINTER_MAC) -> dict:
    info = {
        "rssi": None,
        "signal_bars": 0,
        "signal_quality": "Sconosciuto",
        "signal_advice": "Informazione non disponibile",
        "connected": False,
    }
    # 1. Query real-time HCI connection RSSI from active LE link
    try:
        con_out = subprocess.check_output(["hcitool", "con"], text=True, timeout=1.0)
        m = re.search(rf"<\s*LE\s+{re.escape(mac)}\s+handle\s+(\d+)", con_out, re.IGNORECASE)
        if m:
            info["connected"] = True
            handle = int(m.group(1))
            h_low = f"0x{handle & 0xFF:02x}"
            h_high = f"0x{(handle >> 8) & 0xFF:02x}"
            cmd_out = subprocess.check_output(
                ["hcitool", "cmd", "0x05", "0x0005", h_low, h_high], text=True, timeout=1.0
            )
            event_match = re.search(
                r"01\s+05\s+14\s+00\s+[0-9a-fA-F]{2}\s+[0-9a-fA-F]{2}\s+([0-9a-fA-F]{2})", cmd_out
            )
            if event_match:
                val = int(event_match.group(1), 16)
                rssi = val - 256 if val > 127 else val
                info["rssi"] = rssi
    except Exception as e:
        log.debug("Live HCI RSSI query failed: %s", e)

    # 2. Fallback to bluetoothctl info
    if info["rssi"] is None:
        try:
            out = subprocess.check_output(["bluetoothctl", "info", mac], text=True, timeout=1.5)
            if "Connected: yes" in out:
                info["connected"] = True
            m = re.search(r"RSSI:\s*(?:0x[0-9a-fA-F]+\s*)?\((-?\d+)\)", out)
            if m:
                info["rssi"] = int(m.group(1))
        except Exception:
            pass

    if info["rssi"] is not None:
        rssi = info["rssi"]
        if rssi >= -60:
            info["signal_bars"] = 4
            info["signal_quality"] = "Eccellente"
            info["signal_advice"] = "La stampante è molto vicina al Beelink, segnale perfetto."
        elif rssi >= -70:
            info["signal_bars"] = 3
            info["signal_quality"] = "Buono"
            info["signal_advice"] = "Segnale forte e stabile per stampe rapide."
        elif rssi >= -80:
            info["signal_bars"] = 2
            info["signal_quality"] = "Discreto"
            info["signal_advice"] = "Connessione stabile ma limite consigliato. Evita di allontanarla ulteriormente."
        elif rssi >= -90:
            info["signal_bars"] = 1
            info["signal_quality"] = "Debole"
            info["signal_advice"] = "Segnale debole! La stampante è lontana dal Beelink, possibile ritardo o disconnessione."
        else:
            info["signal_bars"] = 0
            info["signal_quality"] = "Critico"
            info["signal_advice"] = "Segnale critico (troppo lontana)! Avvicinala al Beelink per evitare errori di stampa."

    return info


@app.get("/status")
async def get_status():
    try:
        st = await printer.get_status()
        bt_info = get_bluetooth_info(PRINTER_MAC)
        return {
            "online": True,
            "printing": st.printing,
            "battery_level": st.battery_level,
            "battery_low": st.battery_low,
            "temperature": st.temperature,
            "overheat": st.overheat,
            "mac": PRINTER_MAC,
            "rssi": bt_info["rssi"],
            "signal_bars": bt_info["signal_bars"],
            "signal_quality": bt_info["signal_quality"],
            "signal_advice": bt_info["signal_advice"],
            "connected": bt_info["connected"] or printer.is_connected,
        }
    except Exception as e:
        await printer.disconnect()
        raise HTTPException(status_code=503, detail=str(e))


@app.post("/preview/json")
async def post_preview_json(data: dict = Body(...)):
    job_type = data.get("type", "markdown")
    content = data.get("content", "")
    if not content:
        raise HTTPException(status_code=400, detail="Missing content")
    try:
        img, content_height = render_payload_to_image(data)
        buf = io.BytesIO()
        img.convert("L").save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        feed_lines = int(data.get("feed", 40))
        return {
            "status": "ok",
            "preview": f"data:image/png;base64,{b64}",
            "width": img.width,
            "height": img.height,
            "content_height": content_height,
            "feed_lines": feed_lines,
            "height_mm": round(img.height / 8.0, 1),
            "height_cm": round(img.height / 80.0, 1),
        }
    except Exception as e:
        log.exception("Preview failed: %s", e)
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/print/markdown")
async def post_print_markdown(request: Request):
    body = await request.body()
    text = body.decode("utf-8")
    if not text.strip():
        raise HTTPException(status_code=400, detail="Empty markdown")
    await handle_print_job("markdown", text, source_info=get_client_info(request))
    return {"status": "printed"}


@app.post("/print/text")
async def post_print_text(request: Request):
    body = await request.body()
    text = body.decode("utf-8")
    if not text.strip():
        raise HTTPException(status_code=400, detail="Empty text")
    await handle_print_job("text", text, source_info=get_client_info(request))
    return {"status": "printed"}


@app.post("/print/json")
async def post_print_json(request: Request, data: dict = Body(...)):
    job_type = data.get("type", "markdown")
    content = data.get("content", "")
    if not content:
        raise HTTPException(status_code=400, detail="Missing content")
    await handle_print_job(job_type, content, data, source_info=get_client_info(request))
    return {"status": "printed"}


async def keepalive_loop():
    """Background task to keep BLE connection open and periodically query status to prevent printer auto-sleep."""
    log.info("Starting BLE keepalive background loop (interval: %ds)...", KEEPALIVE_INTERVAL)
    await asyncio.sleep(2)
    while True:
        try:
            st = await printer.get_status()
            log.info("Keepalive ping OK (battery=%d%%, temp=%dC)", st.battery_level, st.temperature)
            if mqtt and mqtt.is_connected():
                mqtt.publish(f"{MQTT_TOPIC_PREFIX}/status", "online", retain=True)
                mqtt.publish(
                    f"{MQTT_TOPIC_PREFIX}/attributes",
                    json.dumps({
                        "battery_level": st.battery_level,
                        "battery_low": st.battery_low,
                        "temperature": st.temperature,
                        "overheat": st.overheat,
                        "printing": st.printing,
                    }),
                    retain=True,
                )
        except asyncio.CancelledError:
            log.info("Keepalive loop cancelled")
            break
        except Exception as e:
            log.warning("Keepalive ping failed: %s", e)
            await printer.disconnect()
            if mqtt and mqtt.is_connected():
                mqtt.publish(f"{MQTT_TOPIC_PREFIX}/status", "offline", retain=True)

        try:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
        except asyncio.CancelledError:
            break


async def mqtt_loop(loop):
    global mqtt
    mqtt = get_mqtt_client()
    mqtt.user_data_set({"loop": loop})
    mqtt.will_set(f"{MQTT_TOPIC_PREFIX}/status", "offline", retain=True)
    mqtt.on_connect = on_mqtt_connect
    mqtt.on_message = on_mqtt_message

    log.info("Connecting to MQTT broker at %s:%d...", MQTT_HOST, MQTT_PORT)
    try:
        mqtt.connect(MQTT_HOST, MQTT_PORT, 60)
        mqtt.loop_start()
    except Exception as e:
        log.warning("Could not connect to MQTT broker (%s), continuing with HTTP only", e)


@app.on_event("startup")
async def startup_event():
    global keepalive_task
    loop = asyncio.get_running_loop()
    await mqtt_loop(loop)
    keepalive_task = asyncio.create_task(keepalive_loop())


@app.on_event("shutdown")
async def shutdown_event():
    global mqtt, keepalive_task
    if keepalive_task:
        keepalive_task.cancel()
    if mqtt:
        mqtt.publish(f"{MQTT_TOPIC_PREFIX}/status", "offline", retain=True)
        mqtt.loop_stop()
        mqtt.disconnect()
    await printer.disconnect()


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=HTTP_PORT)
