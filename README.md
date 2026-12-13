# 🖨️ Thermal Printer (MXW01 / C15) BLE Bridge & Web Studio

Microservizio containerizzato e interfaccia web responsive per stampanti termiche Bluetooth 58mm (**MXW01, C15, Fun Print, TinyPrint**) con protocollo reverse-engineered, keepalive BLE anti-sleep, integrazione Home Assistant (MQTT Discovery), rendering Markdown ed emoji vettoriali, dithering fotografico e simulatore scontrino in tempo reale.

---

## ✨ Funzionalità

* **🌐 Web Studio On-Demand**:
  * **Markdown**: editor con toolbar per titoli, formattazione, checklist `- [ ]`, citazioni, linee e template veloci (Spesa, To-Do, Promemoria).
  * **Testo Normale**: controllo dimensioni font, allineamento, grassetto, monospace e selezione font.
  * **Foto & Immagini**: caricamento file, fotocamera diretta, drag & drop e **incolla diretto dagli appunti (`Ctrl+V`)**.
  * **Simulatore Scontrino**: anteprima raster pixel-perfect a 203 DPI (384 dot) con texture scontrino e calcolo esatto della lunghezza in mm e cm.
* **📡 Telemetria & Diagnostica Hardware**:
  * **Segnale Bluetooth (RSSI)**: lettura decibel in tempo reale (es. `-74 dBm`), meter grafico a 4 tacche e calcolo affidabilità distanza dal server.
  * **Batteria**: percentuale reale (0–100%) e indicazione stato alimentazione / in carica.
  * **Temperatura**: monitoraggio testina termica in °C.
  * **Sensori**: rilevamento carta esaurita, coperchio/sportello aperto, inceppamento.
* **⏱️ Keepalive BLE Continuo**:
  * Mantiene la connessione GATT attiva con ping periodico ogni 60s, risolvendo il timeout di autospegnimento a 3 minuti del firmware della stampante.
  * Riconnessione automatica e resiliente via callback `disconnected_callback`.
* **🏠 Home Assistant (MQTT Auto-Discovery — Opzionale)**:
  * Pubblicazione automatica dei sensori binari in MQTT: stato connessione, carta esaurita, coperchio aperto, batteria scarica.
  * Canali MQTT dedicati per stampa da automazioni Home Assistant o Node-RED.
* **🔤 Supporto Emoji & Font Vettoriali**:
  * Fallback automatico su font `Symbola` per tutti i glifi Unicode emoji (`🛒`, `🍕`, `☕`, `🔥`, `🚀`, `👍`, `❤️`, ecc.) prevenendo rettangoli vuoti.
* **🖼️ Dithering Fotografico Avanzato**:
  * 10 algoritmi di dithering disponibili (Stucki, Floyd-Steinberg, Atkinson stile Mac retrò, Jarvis, Burkes, Sierra, Bayer, Blue Noise, Halftone giornale, Threshold B/N).
  * Regolazione fine di Nitidezza (Sharpen) e Gamma.

---

## 🛠️ Guida al Setup (Step-by-Step)

### 1. Prerequisiti
* **Stampante compatibile**: mini stampante termica Bluetooth 58mm basata su protocollo **MXW01 / C15** (es. *MXW01, C15, Fun Print, TinyPrint* — non compatibile con ESC/POS classiche).
* **Host Linux**: un server Linux (Raspberry Pi, Mini PC, Ubuntu/Debian) con adattatore **Bluetooth Low Energy (BLE)** e **BlueZ / D-Bus** attivi (`sudo systemctl status bluetooth`).
  > **Nota:** Docker Desktop su Windows o macOS non supporta il passthrough nativo di D-Bus/BlueZ verso i container; usa un host Linux nativo.
* **Docker** e **Docker Compose** installati.
* *(Opzionale)* Un broker **MQTT** (es. Mosquitto) e **Home Assistant** se vuoi usare i sensori e la stampa via MQTT. Se non presenti, l'app funziona comunque in modalità HTTP/Web Studio.

### 1.1 BlueZ: forza il bearer LE (solo Linux)

Le stampanti MXW01 annunciano il flag "Simultaneous LE and BR/EDR" anche se non hanno un Bluetooth classico utilizzabile. BlueZ quindi può provare una connessione BR/EDR e fallire con `Page Timeout` (`sudo btmon`). Il bridge prova automaticamente a impostare `PreferredBearer=le`; se la proprietà non è disponibile ignora il problema e continua con la connessione normale, quindi i setup che già funzionano non vengono interrotti.

Se la connessione fallisce con `Page Timeout`, abilita la modalità experimental di BlueZ. In `/etc/bluetooth/main.conf`, sotto `[General]`:

```ini
[General]
Experimental = true
```

Poi riavvia BlueZ:

```bash
sudo systemctl restart bluetooth
```

Verifica che il bridge trovi la stampante e che il bearer sia LE:

```bash
bluetoothctl info AA:BB:CC:DD:EE:FF
# deve contenere: PreferredBearer: le
```

Se la proprietà non compare, BlueZ sta girando senza experimental mode. In quel caso la connessione fallisce con `Page Timeout` e l'errore spiega come abilitarla.

### 2. Clona il repository
```bash
git clone https://github.com/Trifase/thermal-printer.git
cd thermal-printer
```

### 3. Trova il MAC Address Bluetooth della tua stampante
Accendi la stampante termica (non serve fare il pairing classico) e lancia una scansione BLE dall'host Linux:
```bash
bluetoothctl
> scan on
```
Cerca un dispositivo chiamato **`MXW01`** (o `C15` / `GB01` / `TinyPrint`) e annota il suo indirizzo MAC (es. `AA:BB:CC:DD:EE:FF`), poi esci con `scan off` e `exit`.

### 4. Configura `docker-compose.yml`
Apri `docker-compose.yml` e imposta **`PRINTER_MAC`** con il MAC della tua stampante:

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
      - ./logs:/app/logs
    environment:
      - PRINTER_MAC=AA:BB:CC:DD:EE:FF
      - MQTT_HOST=127.0.0.1
      - MQTT_PORT=1883
      - MQTT_TOPIC_PREFIX=printer
      - HA_DISCOVERY=true
      - HTTP_PORT=8058
      - INTENSITY=93
      - KEEPALIVE_INTERVAL=60
```

#### Variabili d'ambiente principali
| Variabile | Default | Descrizione |
| :--- | :--- | :--- |
| `PRINTER_MAC` | — | **Obbligatoria.** Indirizzo MAC BLE della stampante (es. `AA:BB:CC:DD:EE:FF`). |
| `HTTP_PORT` | `8058` | Porta su cui risponde il Web Studio e le API REST. |
| `INTENSITY` | `93` | Intensità di calore della testina termica (`0–127`, `93` = `0x5D`). |
| `KEEPALIVE_INTERVAL` | `60` | Intervallo in secondi del ping BLE per evitare lo standby della stampante. |
| `HA_DISCOVERY` | `true` | Abilita/disabilita MQTT Auto-Discovery per Home Assistant (`false` se non usi HA). |
| `MQTT_HOST` / `MQTT_PORT` | `127.0.0.1` / `1883` | Host e porta del broker MQTT (se irraggiungibile, prosegue comunque in HTTP). |
| `MQTT_TOPIC_PREFIX` | `printer` | Prefisso dei topic MQTT (`printer/print/markdown`, `printer/status`, ecc.). |

### 5. Avvia il container
```bash
docker compose up -d --build
```
Controlla i log per verificare che la stampante si connetta:
```bash
docker logs -f thermal-printer
```
Apri il browser su **`http://<IP-DEL-SERVER>:8058`** per accedere al Web Studio!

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
  "mac": "AA:BB:CC:DD:EE:FF"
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
