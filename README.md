# 🖨️ Thermal Printer (MXW01 / C15) BLE Bridge & Web Studio

Microservizio containerizzato e interfaccia web responsive per stampanti termiche Bluetooth 58mm (MXW01, C15, Fun Print, TinyPrint) con protocollo reverse-engineered, keepalive BLE anti-sleep, integrazione Home Assistant (MQTT Discovery), rendering Markdown ed emoji vettoriali, dithering fotografico e simulatore scontrino in tempo reale.

---

## ✨ Funzionalità

* **🌐 Web Studio On-Demand**:
  * **Markdown**: editor con toolbar per titoli, formattazione, checklist `- [ ]`, citazioni, linee e template veloci (Spesa, To-Do, Promemoria).
  * **Testo Normale**: controllo dimensioni font, allineamento, grassetto, monospace e selezione font.
  * **Foto & Immagini**: caricamento file, fotocamera diretta, drag & drop e **incolla diretto dagli appunti (`Ctrl+V`)**.
  * **Simulatore Scontrino**: anteprima raster pixel-perfect a 203 DPI (384 dot) con texture scontrino e calcolo esatto della lunghezza in mm e cm.
* **📡 Telemetria & Diagnostica Hardware**:
  * **Segnale Bluetooth (RSSI)**: lettura decibel in tempo reale (es. `-74 dBm`), meter grafico a 4 tacche e calcolo affidabilità distanza dal server.
  * **Batteria**: percentuale reale (0-100%) e indicazione stato alimentazione / in carica.
  * **Temperatura**: monitoraggio testina termica in °C.
  * **Sensori**: rilevamento carta esaurita, coperchio/sportello aperto, inceppamento.
* **⏱️ Keepalive BLE Continuo**:
  * Mantiene la connessione GATT attiva con ping periodico ogni 60s, risolvendo il timeout di autospegnimento a 3 minuti del firmware della stampante.
  * Riconnessione automatica e resiliente via callback `disconnected_callback`.
* **🏠 Home Assistant (MQTT Auto-Discovery)**:
  * Pubblicazione automatica dei sensori binari in MQTT: stato connessione, carta esaurita, coperchio aperto, batteria scarica.
  * Canali MQTT dedicati per stampa da automazioni Home Assistant o Node-RED.
* **🔤 Supporto Emoji & Font Vettoriali**:
  * Fallback automatico su font `Symbola` per tutti i glifi Unicode emoji (🛒, 🍕, ☕, 🔥, 🚀, 👍, ❤️, ecc.) prevenendo rettangoli vuoti.
* **🖼️ Dithering Fotografico Avanzato**:
  * 10 algoritmi di dithering disponibili (Stucki, Floyd-Steinberg, Atkinson stile Mac retrò, Jarvis, Burkes, Sierra, Bayer, Blue Noise, Halftone giornale, Threshold B/N).
  * Regolazione fine di Nitidezza (Sharpen) e Gamma.

---

## 🚀 Quick Start con Docker Compose

```yaml
services:
  thermal-printer:
    build: .
    container_name: thermal-printer
    restart: unless-stopped
    privileged: true
    network_mode: host
    volumes:
      - /var/run/dbus:/var/run/dbus
      - /etc/localtime:/etc/localtime:ro
      - ./bridge.py:/app/bridge.py
      - ./web:/app/web
      - ./src:/app
    environment:
      - PRINTER_MAC=48:0F:57:52:D1:A8
      - MQTT_HOST=127.0.0.1
      - MQTT_PORT=1883
      - MQTT_TOPIC_PREFIX=printer
      - HA_DISCOVERY=true
      - HTTP_PORT=8058
      - INTENSITY=93
      - KEEPALIVE_INTERVAL=60
```

Avvio:
```bash
docker compose up -d --build
```

---

## 📡 Specifiche Hardware & Protocollo (MXW01)

| Proprietà | Valore |
| :--- | :--- |
| **Larghezza di stampa** | 384 dot (48 mm utili su rotolo 58 mm) |
| **Risoluzione** | 203 DPI (8 dot/mm) |
| **Header frame** | `0x22 0x21` |
| **BLE Service** | `0000ae30-0000-1000-8000-00805f9b34fb` |
| **Control Char** | `0000ae01-0000-1000-8000-00805f9b34fb` (write without response) |
| **Notify Char** | `0000ae02-0000-1000-8000-00805f9b34fb` |
| **Data Char** | `0000ae03-0000-1000-8000-00805f9b34fb` (raster chunk 48 byte) |
| **Comando 0xA1** | Query stato (restituisce flag, batteria %, temperatura °C) |
| **Comando 0xA2** | Impostazione intensità di calore testina (default `0x5D` = 93) |
| **Comando 0xA9** | Richiesta stampa (specifica numero di linee) |
| **Comando 0xAD** | Flush buffer |
| **Comando 0xAA** | Notifica di completamento stampa |

---

## 🔌 API Endpoints (Porta 8058)

### `GET /`
Restituisce il Web Studio responsive in HTML5/CSS3/vanilla JS.

### `GET /status`
Restituisce lo stato hardware completo:
```json
{
  "online": true,
  "printing": false,
  "out_of_paper": false,
  "cover_open": false,
  "battery_low": false,
  "battery_level": 95,
  "temperature": 34,
  "rssi": -74,
  "signal_bars": 2,
  "signal_quality": "Discreto",
  "signal_advice": "Connessione stabile ma limite consigliato. Evita di allontanarla ulteriormente.",
  "mac": "48:0F:57:52:D1:A8"
}
```

### `POST /preview/json`
Genera l'anteprima termica senza stampare:
```json
{
  "type": "markdown",
  "content": "# Titolo\nLista spesa 🛒",
  "size": 24,
  "feed": 40
}
```
**Risposta**:
```json
{
  "status": "ok",
  "preview": "data:image/png;base64,iVBORw...",
  "width": 384,
  "height": 209,
  "height_mm": 26.1,
  "height_cm": 2.6
}
```

### `POST /print/json`
Invia il lavoro di stampa alla stampante con gli stessi parametri dell'anteprima.

---

## 🤖 Documentazione Tecnica per Sviluppatori & LLM

Per l'architettura dettagliata del sistema, le specifiche di reverse engineering del protocollo BLE (MXW01 / C15), la tabella degli opcode, il meccanismo di keepalive anti-sleep e le linee guida per estendere il codice:

👉 **[DEVELOPMENT.md](DEVELOPMENT.md)**

---

## 📄 Licenza
Progetto sviluppato per uso personale e homelab da [Trifase](https://github.com/Trifase).
